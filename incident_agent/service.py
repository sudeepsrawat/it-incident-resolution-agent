"""Application service: wires dependencies and runs/resumes incident graphs.

Used by the FastAPI app, the CLI and the evaluator.
"""
from __future__ import annotations

import asyncio
import logging
import sys
import uuid
from contextlib import AsyncExitStack
from datetime import datetime, timedelta, timezone
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from incident_agent.config import Settings, get_settings
from incident_agent.graph.builder import compile_graph
from incident_agent.graph.state import AgentDeps
from incident_agent.llm import Models, build_embedder, build_models
from incident_agent.persistence.repository import MemoryRepository, PostgresRepository, Repository
from incident_agent.rag import Embedder
from incident_agent.remediation import RemediationExecutor
from incident_agent.simulation.environment import load_scenario, scenario_id_of
from incident_agent.tools.executor import LocalToolExecutor, MCPToolExecutor, ToolExecutor

log = logging.getLogger(__name__)
ACTIVE_STATUSES = ("open", "investigating", "remediating")


class StaleDecisionError(ValueError):
    """An approval decision that is not bound to the currently pending approval request."""


def selector_loop_factory():
    """psycopg's async driver needs a selector event loop on Windows."""
    return asyncio.SelectorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()


class IncidentService:
    def __init__(self, *, settings: Settings, repo: Repository, tools: ToolExecutor, models: Models,
                 checkpointer: Any, embedder: Embedder):
        self.settings, self.repo, self.tools, self.models = settings, repo, tools, models
        self.embedder = embedder
        self.remediation = RemediationExecutor(repo, settings)
        self.graph = compile_graph(checkpointer)
        self._tasks: dict[str, asyncio.Task] = {}
        self._run_slots = asyncio.Semaphore(max(1, settings.max_concurrent_runs))
        self._stack: AsyncExitStack | None = None
        self._langfuse = None
        if settings.langfuse_enabled:
            try:
                from langfuse import Langfuse

                self._langfuse = Langfuse(public_key=settings.langfuse_public_key,
                                          secret_key=settings.langfuse_secret_key, host=settings.langfuse_host)
            except Exception:  # noqa: BLE001
                log.exception("Langfuse init failed; tracing disabled")

    # ------------------------------------------------------------------ construction
    @classmethod
    async def create(cls, settings: Settings | None = None) -> "IncidentService":
        """Production wiring: Postgres repo + Postgres checkpointer + Ollama + local/MCP tools."""
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        s = settings or get_settings()
        stack = AsyncExitStack()
        repo = await PostgresRepository.connect(s.database_url)
        stack.push_async_callback(repo.close)
        checkpointer = await stack.enter_async_context(AsyncPostgresSaver.from_conn_string(s.database_url))
        await checkpointer.setup()
        embedder = build_embedder(s)
        tools: ToolExecutor = (MCPToolExecutor(s.mcp_url) if s.tool_backend == "mcp"
                               else LocalToolExecutor(repo, embedder, s.incident_history_enabled))
        svc = cls(settings=s, repo=repo, tools=tools, models=build_models(s), checkpointer=checkpointer,
                  embedder=embedder)
        svc._stack = stack
        return svc

    @classmethod
    def in_memory(cls, models: Models, embedder: Embedder, settings: Settings | None = None) -> "IncidentService":
        """Test/offline wiring: in-memory repo and checkpointer."""
        repo = MemoryRepository()
        s = settings or get_settings()
        return cls(settings=s, repo=repo, tools=LocalToolExecutor(repo, embedder, s.incident_history_enabled),
                   models=models, checkpointer=InMemorySaver(), embedder=embedder)

    async def close(self) -> None:
        for t in self._tasks.values():
            t.cancel()
        if self._langfuse:
            self._langfuse.flush()
        if self._stack:
            await self._stack.aclose()

    # ------------------------------------------------------------------ helpers
    def _config(self, incident_id: str) -> dict:
        cfg: dict[str, Any] = {"configurable": {"thread_id": incident_id}, "recursion_limit": 60,
                               "metadata": {"incident_id": incident_id}}
        if self._langfuse:
            from langfuse.langchain import CallbackHandler

            trace_id = uuid.UUID(incident_id).hex
            cfg["callbacks"] = [CallbackHandler(trace_context={"trace_id": trace_id})]
        return cfg

    def _deps(self, environment_id: str) -> AgentDeps:
        try:
            services = load_scenario(environment_id, self.settings.scenarios_dir)["services"]
        except KeyError:
            services = []
        return AgentDeps(settings=self.settings, repo=self.repo, tools=self.tools, models=self.models,
                         remediation=self.remediation, known_services=services)

    async def snapshot(self, incident_id: str) -> dict:
        """Current graph position: pending interrupt (approval) and next nodes."""
        st = await self.graph.aget_state({"configurable": {"thread_id": incident_id}})
        interrupts = [i.value for t in st.tasks for i in (t.interrupts or ())]
        return {"next": list(st.next), "interrupt": interrupts[0] if interrupts else None, "values": st.values}

    # ------------------------------------------------------------------ running
    async def create_incident(self, alert: dict, environment_id: str) -> dict:
        """Every incident gets its own isolated environment ``<scenario>@<incident>``, whatever the
        caller passes, so remediation state can never leak between incidents."""
        base = scenario_id_of(environment_id)
        load_scenario(base, self.settings.scenarios_dir)  # raises KeyError for unknown environments
        iid = str(uuid.uuid4())
        return await self.repo.create_incident(environment_id=f"{base}@{iid.split('-')[0]}", alert=alert,
                                               incident_id=iid)

    async def run(self, incident_id: str, graph_input: Any) -> dict:
        """Run (or resume) until the graph finishes or pauses on an interrupt."""
        incident = await self.repo.get_incident(incident_id)
        if incident is None:
            raise KeyError(incident_id)
        try:
            await self.graph.ainvoke(graph_input, self._config(incident_id),
                                     context=self._deps(incident["environment_id"]))
        except Exception as e:
            log.exception("incident %s failed", incident_id)
            await self.repo.update_incident(incident_id, status="failed", error=f"{type(e).__name__}: {e}")
            await self.repo.add_event(incident_id, "runtime", "failed", {"error": str(e)})
            raise
        snap = await self.snapshot(incident_id)
        if snap["interrupt"]:
            return {"status": "awaiting_approval", "approval_request": snap["interrupt"]}
        return {"status": snap["values"].get("status"), "report_md": snap["values"].get("report_md")}

    async def start(self, incident_id: str) -> dict:
        incident = await self.repo.get_incident(incident_id)
        return await self.run(incident_id, {"incident_id": incident_id, "environment_id": incident["environment_id"],
                                            "alert": incident["alert"]})

    async def resume_with_decision(self, incident_id: str, decision: dict) -> dict:
        """Resume a pending approval. The decision must name the exact approval and plan hash the
        approver reviewed; anything else is refused (StaleDecisionError) before the graph runs."""
        snap = await self.snapshot(incident_id)
        req = snap["interrupt"]
        if not req:
            raise StaleDecisionError("incident is not awaiting approval")
        if decision.get("plan_hash") != req["plan_hash"] or decision.get("approval_id") != req["approval_id"]:
            raise StaleDecisionError("decision does not match the pending approval (approval_id/plan_hash); "
                                     "re-read the approval request")
        return await self.run(incident_id, Command(resume=decision))

    async def decide(self, incident_id: str, decision: str, *, approver: str, comment: str | None = None,
                     approved_indices: list[int] | None = None) -> dict:
        """Convenience for trusted local callers (CLI, evaluator): bind a decision to the pending request."""
        req = (await self.snapshot(incident_id))["interrupt"]
        if not req:
            raise StaleDecisionError("incident is not awaiting approval")
        return await self.resume_with_decision(incident_id, {
            "decision": decision, "approver": approver, "comment": comment,
            "approved_indices": approved_indices or [], "approval_id": req["approval_id"],
            "plan_hash": req["plan_hash"]})

    # ------------------------------------------------------------------ background execution (API)
    def spawn(self, incident_id: str, coro) -> None:
        async def _wrapped():
            try:
                async with self._run_slots:  # queued runs wait here; is_running() is already true
                    await coro
            except Exception:  # noqa: BLE001 - already recorded on the incident
                pass
            finally:
                self._tasks.pop(incident_id, None)

        if incident_id in self._tasks:
            raise RuntimeError("incident already running")
        self._tasks[incident_id] = asyncio.create_task(_wrapped())

    def is_running(self, incident_id: str) -> bool:
        return incident_id in self._tasks

    async def recover(self) -> list[str]:
        """Resume incidents interrupted by a crash/restart from their last checkpoint.

        Only incidents created within ``recover_max_age_hours`` are resumed, and resumed runs share
        the ``max_concurrent_runs`` slots, so a restart never floods the model server with old work."""
        resumed = []
        cutoff = datetime.now(timezone.utc) - timedelta(hours=self.settings.recover_max_age_hours)
        skipped = 0
        for row in await self.repo.list_incidents(limit=200):
            if row["status"] not in ACTIVE_STATUSES:
                continue
            created = row.get("created_at")
            if isinstance(created, datetime) and (created if created.tzinfo else
                                                  created.replace(tzinfo=timezone.utc)) < cutoff:
                skipped += 1
                continue
            iid = str(row["id"])
            snap = await self.snapshot(iid)
            if snap["interrupt"]:
                await self.repo.update_incident(iid, status="awaiting_approval")
            elif snap["next"]:
                log.info("resuming incident %s from checkpoint at %s", iid, snap["next"])
                self.spawn(iid, self.run(iid, None))
                resumed.append(iid)
            elif row["status"] == "open":
                self.spawn(iid, self.start(iid))
                resumed.append(iid)
        if skipped:
            log.info("not resuming %d incident(s) older than %.0f h", skipped, self.settings.recover_max_age_hours)
        return resumed

    # ------------------------------------------------------------------ observability
    def score(self, incident_id: str, name: str, value: float, comment: str | None = None) -> None:
        if not self._langfuse:
            return
        try:
            self._langfuse.create_score(trace_id=uuid.UUID(incident_id).hex, name=name, value=value, comment=comment)
        except Exception:  # noqa: BLE001
            log.exception("failed to push langfuse score")
