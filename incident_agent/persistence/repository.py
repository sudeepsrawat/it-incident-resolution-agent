"""Persistence for incident history, agent traces, approvals, actions and the knowledge base.

``PostgresRepository`` is the real implementation; ``MemoryRepository`` mirrors it
for unit tests and quick offline runs.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from datetime import timedelta

import numpy as np
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

EXECUTABLE = ("approved", "partial", "auto_approved")

MIGRATIONS_DIR = Path(__file__).parent / "migrations"

INCIDENT_FIELDS = {
    "status", "triage", "findings", "root_cause_category", "root_cause", "confidence",
    "remediation_plan", "verification", "report_md", "metrics", "error", "resolved_at", "severity",
}
JSON_FIELDS = {"triage", "findings", "remediation_plan", "verification", "metrics", "alert"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _jsonable(v: Any) -> Any:
    return json.loads(json.dumps(v, default=str))


def cosine_top_k(query: list[float], rows: list[dict], k: int) -> list[dict]:
    if not rows:
        return []
    mat = np.asarray([r["embedding"] for r in rows], dtype=np.float32)
    q = np.asarray(query, dtype=np.float32)
    sims = mat @ q / (np.linalg.norm(mat, axis=1) * np.linalg.norm(q) + 1e-9)
    order = np.argsort(-sims)[:k]
    return [{**{kk: vv for kk, vv in rows[i].items() if kk != "embedding"}, "score": float(sims[i])} for i in order]


class Repository(Protocol):
    async def create_incident(self, *, environment_id: str, alert: dict, incident_id: str | None = None) -> dict: ...
    async def update_incident(self, incident_id: str, **fields: Any) -> None: ...
    async def get_incident(self, incident_id: str) -> dict | None: ...
    async def list_incidents(self, limit: int = 50, status: str | None = None) -> list[dict]: ...
    async def add_event(self, incident_id: str, node: str, event_type: str, payload: dict | None = None) -> None: ...
    async def list_events(self, incident_id: str) -> list[dict]: ...
    async def create_approval(self, incident_id: str, plan: list[dict], plan_hash: str, *, status: str = "pending",
                              approver: str | None = None, approved_indices: list[int] | None = None,
                              comment: str | None = None, context: dict | None = None) -> dict: ...
    async def decide_approval(self, approval_id: int, *, status: str, approved_indices: list[int], approver: str,
                              comment: str | None) -> dict | None: ...
    async def get_approval(self, approval_id: int) -> dict | None: ...
    async def get_latest_approval(self, incident_id: str) -> dict | None: ...
    async def get_pending_approval(self, incident_id: str) -> dict | None: ...
    async def consume_approval(self, approval_id: int) -> None: ...
    async def begin_execution(self, *, execution_id: str, incident_id: str, environment_id: str, approval_id: int,
                              action_index: int, action: str, params: dict, risk: str,
                              lease_s: float = 120.0) -> tuple[dict | None, bool]:
        """Reserve an execution. Returns (existing row, False) for a known execution_id,
        (None, False) if the approval is no longer the current executable one, else (new row, True).
        The approval check and the reservation happen atomically per incident."""
        ...
    async def finish_execution(self, execution_id: str, status: str, result: dict) -> None: ...
    async def list_actions(self, *, environment_id: str | None = None, incident_id: str | None = None) -> list[dict]: ...
    async def search_past_incidents(self, query: str, k: int = 3, exclude_id: str | None = None) -> list[dict]: ...
    async def upsert_runbook_chunks(self, chunks: list[dict]) -> int: ...
    async def runbook_vector_search(self, embedding: list[float], k: int) -> list[dict]: ...
    async def runbook_keyword_search(self, query: str, k: int) -> list[dict]: ...
    async def save_eval_run(self, run_id: str, config: dict, summary: dict, results: list[dict]) -> None: ...


# --------------------------------------------------------------------------
# PostgreSQL
# --------------------------------------------------------------------------
class PostgresRepository:
    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool
        self.has_pgvector = False

    @classmethod
    async def connect(cls, dsn: str, migrate: bool = True) -> "PostgresRepository":
        pool = AsyncConnectionPool(dsn, min_size=1, max_size=10, open=False,
                                   kwargs={"autocommit": True, "row_factory": dict_row})
        await pool.open(wait=True, timeout=15)
        repo = cls(pool)
        if migrate:
            await repo.migrate()
        await repo._detect_pgvector()
        return repo

    async def close(self) -> None:
        await self.pool.close()

    async def migrate(self) -> None:
        """Apply every migration in order (all are idempotent); pgvector only when available."""
        async with self.pool.connection() as conn:
            avail = await (await conn.execute(
                "SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")).fetchone()
            for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
                if "pgvector" in path.name and not avail:
                    continue
                await conn.execute(path.read_text(encoding="utf-8"))

    async def _detect_pgvector(self) -> None:
        async with self.pool.connection() as conn:
            row = await (await conn.execute(
                "SELECT 1 FROM information_schema.columns WHERE table_name='runbook_chunks' "
                "AND column_name='embedding_vec'")).fetchone()
            self.has_pgvector = bool(row)

    # ---- incidents ----
    async def create_incident(self, *, environment_id: str, alert: dict, incident_id: str | None = None) -> dict:
        iid = incident_id or str(uuid.uuid4())
        async with self.pool.connection() as conn:
            row = await (await conn.execute(
                """INSERT INTO incidents (id, thread_id, environment_id, title, service, severity, alert)
                   VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING *""",
                (iid, iid, environment_id, alert.get("title", "untitled"), alert.get("service"),
                 alert.get("severity"), Jsonb(_jsonable(alert))))).fetchone()
        return row

    async def update_incident(self, incident_id: str, **fields: Any) -> None:
        cols = {k: v for k, v in fields.items() if k in INCIDENT_FIELDS}
        if not cols:
            return
        sets, vals = [], []
        for k, v in cols.items():
            sets.append(f"{k} = %s")
            vals.append(Jsonb(_jsonable(v)) if k in JSON_FIELDS and v is not None else v)
        sets.append("updated_at = now()")
        async with self.pool.connection() as conn:
            await conn.execute(f"UPDATE incidents SET {', '.join(sets)} WHERE id = %s", (*vals, incident_id))

    async def get_incident(self, incident_id: str) -> dict | None:
        async with self.pool.connection() as conn:
            return await (await conn.execute(
                "SELECT * FROM incidents WHERE id = %s", (incident_id,))).fetchone()

    async def list_incidents(self, limit: int = 50, status: str | None = None) -> list[dict]:
        q = ("SELECT id, title, service, severity, status, root_cause_category, confidence, created_at, "
             "resolved_at FROM incidents")
        args: tuple = ()
        if status:
            q += " WHERE status = %s"
            args = (status,)
        q += " ORDER BY created_at DESC LIMIT %s"
        async with self.pool.connection() as conn:
            return await (await conn.execute(q, (*args, limit))).fetchall()

    # ---- events / trace ----
    async def add_event(self, incident_id: str, node: str, event_type: str, payload: dict | None = None) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO incident_events (incident_id, node, event_type, payload) VALUES (%s, %s, %s, %s)",
                (incident_id, node, event_type, Jsonb(_jsonable(payload or {}))))

    async def list_events(self, incident_id: str) -> list[dict]:
        async with self.pool.connection() as conn:
            return await (await conn.execute(
                "SELECT ts, node, event_type, payload FROM incident_events WHERE incident_id = %s ORDER BY id",
                (incident_id,))).fetchall()

    # ---- approvals (bound to an immutable plan hash) ----
    async def create_approval(self, incident_id: str, plan: list[dict], plan_hash: str, *, status: str = "pending",
                              approver: str | None = None, approved_indices: list[int] | None = None,
                              comment: str | None = None, context: dict | None = None) -> dict:
        async with self.pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s::text))", (str(incident_id),))
                # A new plan makes every earlier, not-yet-consumed approval stale.
                await conn.execute(
                    "UPDATE approvals SET status='superseded' WHERE incident_id=%s "
                    "AND status IN ('pending','approved','partial','auto_approved')", (incident_id,))
                return await (await conn.execute(
                    """INSERT INTO approvals (incident_id, requested_actions, plan_hash, status, approver,
                                              approved_indices, comment, decision, decided_at, context)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, CASE WHEN %s = 'pending' THEN NULL ELSE now() END, %s)
                       RETURNING *""",
                    (incident_id, Jsonb(_jsonable(plan)), plan_hash, status, approver,
                     Jsonb(approved_indices) if approved_indices is not None else None, comment,
                     None if status == "pending" else status, status,
                     Jsonb(_jsonable(context)) if context is not None else None))).fetchone()

    async def decide_approval(self, approval_id: int, *, status: str, approved_indices: list[int], approver: str,
                              comment: str | None) -> dict | None:
        """Atomic pending -> decided transition; returns None if it was not pending (already decided/stale)."""
        async with self.pool.connection() as conn:
            return await (await conn.execute(
                """UPDATE approvals SET status=%s, decision=%s, approved_indices=%s, approver=%s, comment=%s,
                          decided_at=now()
                   WHERE id=%s AND status='pending' RETURNING *""",
                (status, status, Jsonb(approved_indices), approver, comment, approval_id))).fetchone()

    async def get_approval(self, approval_id: int) -> dict | None:
        async with self.pool.connection() as conn:
            return await (await conn.execute("SELECT * FROM approvals WHERE id=%s", (approval_id,))).fetchone()

    async def get_latest_approval(self, incident_id: str) -> dict | None:
        async with self.pool.connection() as conn:
            return await (await conn.execute(
                "SELECT * FROM approvals WHERE incident_id=%s ORDER BY id DESC LIMIT 1", (incident_id,))).fetchone()

    async def get_pending_approval(self, incident_id: str) -> dict | None:
        async with self.pool.connection() as conn:
            return await (await conn.execute(
                "SELECT * FROM approvals WHERE incident_id=%s AND status='pending' ORDER BY id DESC LIMIT 1",
                (incident_id,))).fetchone()

    async def consume_approval(self, approval_id: int) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE approvals SET status='consumed', consumed_at=now() WHERE id=%s "
                "AND status IN ('approved','partial','auto_approved')", (approval_id,))

    # ---- remediation executions (idempotent by execution_id) ----
    async def begin_execution(self, *, execution_id: str, incident_id: str, environment_id: str, approval_id: int,
                              action_index: int, action: str, params: dict, risk: str,
                              lease_s: float = 120.0) -> tuple[dict | None, bool]:
        async with self.pool.connection() as conn:
            async with conn.transaction():
                if incident_id is not None:  # same lock as create_approval: no supersede can interleave
                    await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s::text))", (str(incident_id),))
                existing = await (await conn.execute(
                    "SELECT * FROM remediation_actions WHERE execution_id=%s", (execution_id,))).fetchone()
                if existing:
                    return existing, False
                if incident_id is not None and approval_id:
                    cur = await (await conn.execute(
                        "SELECT id, status FROM approvals WHERE incident_id=%s ORDER BY id DESC LIMIT 1",
                        (incident_id,))).fetchone()
                    if not cur or cur["id"] != approval_id or cur["status"] not in EXECUTABLE:
                        return None, False
                row = await (await conn.execute(
                    """INSERT INTO remediation_actions (execution_id, incident_id, environment_id, approval_id,
                                                        action_index, action, params, risk, status, result,
                                                        lease_expires_at)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'started', '{}'::jsonb,
                               now() + make_interval(secs => %s))
                       ON CONFLICT (execution_id) WHERE execution_id IS NOT NULL DO NOTHING RETURNING *""",
                    (execution_id, incident_id, environment_id, approval_id or None, action_index, action,
                     Jsonb(_jsonable(params)), risk, lease_s))).fetchone()
                if row:
                    return row, True
                return await (await conn.execute(
                    "SELECT * FROM remediation_actions WHERE execution_id=%s", (execution_id,))).fetchone(), False

    async def finish_execution(self, execution_id: str, status: str, result: dict) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE remediation_actions SET status=%s, result=%s, updated_at=now() WHERE execution_id=%s",
                (status, Jsonb(_jsonable(result)), execution_id))

    async def list_actions(self, *, environment_id: str | None = None, incident_id: str | None = None) -> list[dict]:
        if environment_id:
            q, a = "SELECT * FROM remediation_actions WHERE environment_id=%s ORDER BY id", (environment_id,)
        else:
            q, a = "SELECT * FROM remediation_actions WHERE incident_id=%s ORDER BY id", (incident_id,)
        async with self.pool.connection() as conn:
            return await (await conn.execute(q, a)).fetchall()

    async def search_past_incidents(self, query: str, k: int = 3, exclude_id: str | None = None) -> list[dict]:
        async with self.pool.connection() as conn:
            return await (await conn.execute(
                """SELECT id, title, root_cause_category, root_cause, remediation_plan, status, created_at,
                          ts_rank(search_tsv, q) AS score
                   FROM incidents, websearch_to_tsquery('english', %s) q
                   WHERE search_tsv @@ q AND status IN ('resolved', 'unresolved') AND id::text <> %s
                   ORDER BY score DESC LIMIT %s""",
                (_or_query(query), exclude_id or "", k))).fetchall()

    # ---- knowledge base ----
    async def upsert_runbook_chunks(self, chunks: list[dict]) -> int:
        async with self.pool.connection() as conn:
            for c in chunks:
                await conn.execute(
                    """INSERT INTO runbook_chunks (doc_id, title, section, content, embedding)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (doc_id, section) DO UPDATE
                       SET title=EXCLUDED.title, content=EXCLUDED.content, embedding=EXCLUDED.embedding""",
                    (c["doc_id"], c["title"], c["section"], c["content"], c["embedding"]))
            if self.has_pgvector:
                await conn.execute("UPDATE runbook_chunks SET embedding_vec = embedding::vector")
        return len(chunks)

    async def runbook_vector_search(self, embedding: list[float], k: int) -> list[dict]:
        async with self.pool.connection() as conn:
            if self.has_pgvector:
                return await (await conn.execute(
                    """SELECT doc_id, title, section, content, 1 - (embedding_vec <=> %s::real[]::vector) AS score
                       FROM runbook_chunks ORDER BY embedding_vec <=> %s::real[]::vector LIMIT %s""",
                    (embedding, embedding, k))).fetchall()
            rows = await (await conn.execute(
                "SELECT doc_id, title, section, content, embedding FROM runbook_chunks")).fetchall()
        return cosine_top_k(embedding, rows, k)

    async def runbook_keyword_search(self, query: str, k: int) -> list[dict]:
        async with self.pool.connection() as conn:
            return await (await conn.execute(
                """SELECT doc_id, title, section, content, ts_rank(tsv, q) AS score
                   FROM runbook_chunks, websearch_to_tsquery('english', %s) q
                   WHERE tsv @@ q ORDER BY score DESC LIMIT %s""",
                (_or_query(query), k))).fetchall()

    # ---- eval ----
    async def save_eval_run(self, run_id: str, config: dict, summary: dict, results: list[dict]) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("INSERT INTO eval_runs (id, config, summary) VALUES (%s, %s, %s)",
                               (run_id, Jsonb(_jsonable(config)), Jsonb(_jsonable(summary))))
            for r in results:
                await conn.execute(
                    "INSERT INTO eval_results (run_id, scenario_id, incident_id, result) VALUES (%s, %s, %s, %s)",
                    (run_id, r["scenario_id"], r.get("incident_id"), Jsonb(_jsonable(r))))


def _or_query(text: str) -> str:
    """websearch_to_tsquery ANDs terms; OR them so long natural-language queries still match."""
    words = [w for w in "".join(ch if ch.isalnum() else " " for ch in text).split() if len(w) > 2]
    return " or ".join(words[:30]) or text


# --------------------------------------------------------------------------
# In-memory (tests / offline)
# --------------------------------------------------------------------------
class MemoryRepository:
    has_pgvector = False

    def __init__(self) -> None:
        self.incidents: dict[str, dict] = {}
        self.events: list[dict] = []
        self.approvals: list[dict] = []
        self.actions: list[dict] = []
        self.chunks: list[dict] = []
        self.eval_runs: list[dict] = []

    async def close(self) -> None:
        pass

    async def create_incident(self, *, environment_id: str, alert: dict, incident_id: str | None = None) -> dict:
        iid = incident_id or str(uuid.uuid4())
        row = {"id": iid, "thread_id": iid, "environment_id": environment_id, "title": alert.get("title"),
               "service": alert.get("service"), "severity": alert.get("severity"), "alert": alert,
               "status": "open", "created_at": _now(), "updated_at": _now(), "resolved_at": None}
        self.incidents[iid] = row
        return dict(row)

    async def update_incident(self, incident_id: str, **fields: Any) -> None:
        self.incidents[incident_id].update({k: v for k, v in fields.items() if k in INCIDENT_FIELDS},
                                           updated_at=_now())

    async def get_incident(self, incident_id: str) -> dict | None:
        r = self.incidents.get(incident_id)
        return dict(r) if r else None

    async def list_incidents(self, limit: int = 50, status: str | None = None) -> list[dict]:
        rows = [r for r in self.incidents.values() if not status or r["status"] == status]
        return sorted(rows, key=lambda r: r["created_at"], reverse=True)[:limit]

    async def add_event(self, incident_id: str, node: str, event_type: str, payload: dict | None = None) -> None:
        self.events.append({"incident_id": incident_id, "ts": _now(), "node": node, "event_type": event_type,
                            "payload": _jsonable(payload or {})})

    async def list_events(self, incident_id: str) -> list[dict]:
        return [e for e in self.events if e["incident_id"] == incident_id]

    async def create_approval(self, incident_id: str, plan: list[dict], plan_hash: str, *, status: str = "pending",
                              approver: str | None = None, approved_indices: list[int] | None = None,
                              comment: str | None = None, context: dict | None = None) -> dict:
        for a in self.approvals:
            if a["incident_id"] == incident_id and a["status"] in ("pending", "approved", "partial", "auto_approved"):
                a["status"] = "superseded"
        row = {"id": len(self.approvals) + 1, "incident_id": incident_id, "requested_actions": _jsonable(plan),
               "plan_hash": plan_hash, "status": status, "decision": None if status == "pending" else status,
               "approver": approver, "approved_indices": approved_indices, "comment": comment,
               "consumed_at": None, "context": _jsonable(context) if context is not None else None}
        self.approvals.append(row)
        return dict(row)

    async def decide_approval(self, approval_id: int, *, status: str, approved_indices: list[int], approver: str,
                              comment: str | None) -> dict | None:
        a = self._approval(approval_id)
        if a is None or a["status"] != "pending":
            return None
        a.update(status=status, decision=status, approved_indices=approved_indices, approver=approver,
                 comment=comment, decided_at=_now())
        return dict(a)

    def _approval(self, approval_id: int) -> dict | None:
        return next((a for a in self.approvals if a["id"] == approval_id), None)

    async def get_approval(self, approval_id: int) -> dict | None:
        a = self._approval(approval_id)
        return dict(a) if a else None

    async def get_latest_approval(self, incident_id: str) -> dict | None:
        rows = [a for a in self.approvals if a["incident_id"] == incident_id]
        return dict(rows[-1]) if rows else None

    async def get_pending_approval(self, incident_id: str) -> dict | None:
        for a in reversed(self.approvals):
            if a["incident_id"] == incident_id and a["status"] == "pending":
                return dict(a)
        return None

    async def consume_approval(self, approval_id: int) -> None:
        a = self._approval(approval_id)
        if a and a["status"] in ("approved", "partial", "auto_approved"):
            a.update(status="consumed", consumed_at=_now())

    async def begin_execution(self, *, execution_id: str, incident_id: str, environment_id: str, approval_id: int,
                              action_index: int, action: str, params: dict, risk: str,
                              lease_s: float = 120.0) -> tuple[dict | None, bool]:
        for a in self.actions:  # single event loop: this whole method is atomic
            if a.get("execution_id") == execution_id:
                return dict(a), False
        if incident_id is not None and approval_id:
            rows = [a for a in self.approvals if a["incident_id"] == incident_id]
            if not rows or rows[-1]["id"] != approval_id or rows[-1]["status"] not in EXECUTABLE:
                return None, False
        row = {"execution_id": execution_id, "incident_id": incident_id, "environment_id": environment_id,
               "approval_id": approval_id, "action_index": action_index, "action": action,
               "params": _jsonable(params), "risk": risk, "status": "started", "result": {},
               "updated_at": _now(), "lease_expires_at": _now() + timedelta(seconds=lease_s)}
        self.actions.append(row)
        return dict(row), True

    async def finish_execution(self, execution_id: str, status: str, result: dict) -> None:
        for a in self.actions:
            if a.get("execution_id") == execution_id:
                a.update(status=status, result=_jsonable(result), updated_at=_now())

    async def list_actions(self, *, environment_id: str | None = None, incident_id: str | None = None) -> list[dict]:
        if environment_id:
            return [a for a in self.actions if a["environment_id"] == environment_id]
        return [a for a in self.actions if a["incident_id"] == incident_id]

    async def search_past_incidents(self, query: str, k: int = 3, exclude_id: str | None = None) -> list[dict]:
        terms = set(_or_query(query).lower().split(" or "))
        scored = []
        for r in self.incidents.values():
            if r["id"] == exclude_id or r["status"] not in ("resolved", "unresolved"):
                continue
            text = f"{r.get('title')} {r.get('root_cause')} {r.get('root_cause_category')}".lower()
            s = sum(t in text for t in terms)
            if s:
                scored.append((s, r))
        return [dict(r, score=s) for s, r in sorted(scored, key=lambda x: -x[0])[:k]]

    async def upsert_runbook_chunks(self, chunks: list[dict]) -> int:
        keyed = {(c["doc_id"], c["section"]): c for c in self.chunks}
        keyed.update({(c["doc_id"], c["section"]): c for c in chunks})
        self.chunks = list(keyed.values())
        return len(chunks)

    async def runbook_vector_search(self, embedding: list[float], k: int) -> list[dict]:
        return cosine_top_k(embedding, self.chunks, k)

    async def runbook_keyword_search(self, query: str, k: int) -> list[dict]:
        terms = set(_or_query(query).lower().split(" or "))
        scored = []
        for c in self.chunks:
            text = f"{c['title']} {c['section']} {c['content']}".lower()
            s = sum(t in text for t in terms)
            if s:
                scored.append((s, c))
        return [{**{kk: vv for kk, vv in c.items() if kk != "embedding"}, "score": float(s)}
                for s, c in sorted(scored, key=lambda x: -x[0])[:k]]

    async def save_eval_run(self, run_id: str, config: dict, summary: dict, results: list[dict]) -> None:
        self.eval_runs.append({"id": run_id, "config": config, "summary": summary, "results": results})
