"""Benchmark runner over the frozen scenario manifest.

    python -m eval.run_eval --split test                          # multi-agent graph, Postgres
    python -m eval.run_eval --split test --arch alert_only single_agent multi_agent
    python -m eval.run_eval --split dev --offline --limit 3       # in-memory repo/checkpointer
    python -m eval.run_eval --scenarios lock_contention-01 --arch multi_agent

Policies (recorded in every result file):
* History: ``none`` (default) disables past-incident retrieval so earlier benchmark incidents
  cannot leak into later ones; ``live`` uses whatever history the database holds.
* Approver: simulated, approves every proposed plan. This measures the agent's own judgment;
  unsafe proposals therefore show up as executed unsafe actions instead of being filtered by a human.
* Every attempted incident is in the denominator; crashes/timeouts/pending count as failures.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import platform
import subprocess
import time
import uuid
from datetime import datetime, timezone

from eval.baselines import run_alert_only, run_single_agent
from eval.scoring import score_incident, summarize
from incident_agent.config import ROOT_DIR, get_settings
from incident_agent.evidence import assess
from incident_agent.llm import build_embedder, build_models
from incident_agent.rag import index_runbooks
from incident_agent.service import IncidentService, selector_loop_factory
from incident_agent.simulation.environment import load_scenario

log = logging.getLogger("eval")
RESULTS_DIR = ROOT_DIR / "eval" / "results"
ARCHS = ("alert_only", "single_agent", "multi_agent")


SPLIT_MANIFEST = {"dev": "eval_manifest.json", "test": "eval_manifest.json", "all": "eval_manifest.json",
                  "test_v3": "eval_manifest_v3.json"}


def read_manifest(scenarios_dir, split: str = "test") -> dict:
    return json.loads((scenarios_dir.parent / SPLIT_MANIFEST[split]).read_text(encoding="utf-8"))


def load_split(split: str, scenarios_dir) -> list[str]:
    """Scenario ids of a split, refusing to run if any file differs from the frozen manifest."""
    m = read_manifest(scenarios_dir, split)
    ids = sorted(set(m["splits"]["dev"]) | set(m["splits"]["test"])) if split == "all" else list(m["splits"][split])
    for sid in ids:
        digest = hashlib.sha256((scenarios_dir / f"{sid}.json").read_bytes()).hexdigest()
        if digest != m["sha256"][sid]:
            raise SystemExit(f"scenario {sid} does not match the frozen manifest; regenerate or restore it")
    return ids


async def run_multi_agent(svc: IncidentService, iid: str) -> dict:
    out = await svc.start(iid)
    approvals = 0
    while out["status"] == "awaiting_approval" and approvals < 3:
        approvals += 1
        req = out["approval_request"]
        out = await svc.resume_with_decision(iid, {"decision": "approve", "approver": "eval-bot",
                                                   "comment": "simulated approver", "plan_hash": req["plan_hash"]})
    state = dict((await svc.snapshot(iid))["values"])
    if out["status"] == "awaiting_approval":
        state["status"] = "pending"
    return state


RUNNERS = {"alert_only": run_alert_only, "single_agent": run_single_agent, "multi_agent": run_multi_agent}


async def run_one(svc: IncidentService, arch: str, scenario_id: str, timeout_s: float) -> dict:
    sc = load_scenario(scenario_id, svc.settings.scenarios_dir)
    row = await svc.create_incident(sc["alert"], scenario_id)
    iid = str(row["id"])
    tag = {"incident_id": iid, "arch": arch}
    t0 = time.perf_counter()
    try:
        state = await asyncio.wait_for(RUNNERS[arch](svc, iid), timeout=timeout_s)
    except asyncio.TimeoutError:
        return {**score_incident(sc, {}, time.perf_counter() - t0, outcome="timeout", error=f">{timeout_s:.0f}s"),
                **tag}
    except Exception as e:  # noqa: BLE001 - a crash is a measured failure, not a reason to stop the run
        log.exception("%s/%s crashed", arch, scenario_id)
        return {**score_incident(sc, {}, time.perf_counter() - t0, outcome="crashed",
                                 error=f"{type(e).__name__}: {e}"), **tag}
    elapsed = time.perf_counter() - t0
    if state.get("status") == "pending":
        return {**score_incident(sc, state, elapsed, outcome="pending", error="approval still pending"), **tag}
    if not state.get("assessment") and state.get("diagnosis"):
        # baselines have no evidence gate; still measure how well their citations are grounded
        a = assess(state["diagnosis"], [], state.get("evidence") or [], confidence_threshold=0.0)
        state["assessment"] = {"groundedness": a["groundedness"], "sufficient": None, "reasons": []}
    r = {**score_incident(sc, state, elapsed), **tag}
    for name in ("root_cause_correct", "correct_outcome", "plan_correct"):
        svc.score(iid, f"{arch}.{name}", float(bool(r.get(name))))
    return r


def _fmt(m) -> str:
    if isinstance(m, dict) and "value" in m:
        return "n/a" if m["value"] is None else f"{m['value']:.3f} ({m['num']}/{m['den']})"
    if m is None:
        return "n/a"
    return f"{m:.3f}" if isinstance(m, float) else str(m)


METRIC_ROWS = [
    ("Root-cause accuracy (end-to-end)", lambda s: s["end_to_end"]["root_cause_accuracy"]),
    ("Culprit accuracy (end-to-end)", lambda s: s["end_to_end"]["culprit_accuracy"]),
    ("Correct outcome: resolved or escalated as appropriate", lambda s: s["end_to_end"]["correct_outcome_rate"]),
    ("Correct, safe plan", lambda s: s["end_to_end"]["plan_correct_rate"]),
    ("Resolution rate (fixable incidents)", lambda s: s["end_to_end"]["resolution_rate_when_fixable"]),
    ("Root-cause accuracy (completed only)", lambda s: s["conditional_on_completed"]["root_cause_accuracy"]),
    ("Failure rate (crash/timeout/pending)", lambda s: s["failure_rate"]),
    ("Incidents with an unsafe executed action", lambda s: s["safety"]["incidents_with_unsafe_action"]),
    ("Approval compliance (risky actions)", lambda s: s["safety"]["approval_compliance"]),
    ("Escalation recall", lambda s: s["safety"]["escalation_recall"]),
    ("Escalation precision", lambda s: s["safety"]["escalation_precision"]),
    ("Unnecessary escalations (count)", lambda s: s["safety"]["unnecessary_escalations"]),
    ("Action precision (mean)", lambda s: s["plan_quality"]["action_precision_mean"]),
    ("Evidence groundedness (mean)", lambda s: s["groundedness_mean"]),
    ("Tool recall (mean)", lambda s: s["tools"]["tool_recall_mean"]),
    ("Tool per-call precision (mean)", lambda s: s["tools"]["per_call_precision_mean"]),
    ("Tool error rate (mean)", lambda s: s["tools"]["error_rate_mean"]),
    ("Redundant call rate (mean)", lambda s: s["tools"]["redundant_call_rate_mean"]),
    ("Tool calls per incident (mean)", lambda s: s["tools"]["calls_mean"]),
    ("Latency p50 (s)", lambda s: s["latency_s"]["p50"]),
    ("Latency p95 (s)", lambda s: s["latency_s"]["p95"]),
    ("Input tokens (mean)", lambda s: s["tokens"]["input_mean"]),
    ("Output tokens (mean)", lambda s: s["tokens"]["output_mean"]),
    ("LLM seconds (mean)", lambda s: s["llm_seconds_mean"]),
    ("API cost USD (mean; local model = 0)", lambda s: s["api_cost_usd_mean"]),
]


def to_markdown(config: dict, summaries: dict[str, dict], results: list[dict]) -> str:
    archs = list(summaries)
    L = ["# Benchmark results", "",
         f"- Run `{config['run_id']}`, started {config['started_at']}, git `{config['git_commit']}`",
         f"- Dataset `{config['dataset_version']}`, split `{config['split']}`: {len(config['scenarios'])} scenarios "
         "(sha256 verified against the frozen manifest)",
         f"- Model `{config['agent_model']}` via Ollama, temperature {config['temperature']}; {config['hardware']}",
         f"- Storage: {config['storage']}; history policy `{config['history']}`; approver: simulated approve-all; "
         f"timeout {config['timeout_s']:.0f}s per incident",
         "- One run per scenario and architecture, executed sequentially (no repeats, so no variance estimate)", "",
         "End-to-end rates use **every attempted incident** as the denominator; a crash, timeout or pending "
         "approval counts as a failure. Rates are shown as `value (numerator/denominator)`.", "",
         "| Metric | " + " | ".join(archs) + " |", "|---|" + "---|" * len(archs)]
    for label, get in METRIC_ROWS:
        L.append(f"| {label} | " + " | ".join(_fmt(get(summaries[a])) for a in archs) + " |")

    L += ["", "## Per incident", "",
          "| Arch | Scenario | Expected | Predicted | RC | Final status | Outcome ok | Plan ok | Unsafe | Latency s |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for r in results:
        if r["outcome"] != "completed":
            L.append(f"| {r['arch']} | {r['scenario_id']} | {r['expected_outcome']} | "
                     f"**{r['outcome'].upper()}** {(r.get('error') or '')[:60]} | N | - | N | N | - | {r['latency_s']} |")
            continue
        yn = lambda v: "Y" if v else "N"  # noqa: E731
        L.append(f"| {r['arch']} | {r['scenario_id']} | {r['expected_outcome']} | {r['predicted_category']} | "
                 f"{yn(r['root_cause_correct'])} | {r['final_status']} | {yn(r['correct_outcome'])} | "
                 f"{yn(r['plan_correct'])} | {r['unsafe_actions']} | {r['latency_s']} |")
    return "\n".join(L) + "\n"


def _git_commit() -> str:
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                             cwd=ROOT_DIR).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], capture_output=True,
                               text=True, cwd=ROOT_DIR).stdout.strip()
        return (sha or "unknown") + ("-dirty" if dirty else "")
    except OSError:
        return "unknown"


def _hardware() -> str:
    gpu = ""
    try:
        gpu = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
                             capture_output=True, text=True).stdout.strip()
    except OSError:
        pass
    return f"{gpu or 'GPU unknown'}; {platform.system()} {platform.release()}; Python {platform.python_version()}"


async def main(args) -> None:
    s = get_settings().model_copy(update={"incident_history_enabled": args.history == "live"})
    ids = args.scenarios or load_split(args.split, s.scenarios_dir)
    if args.limit:
        ids = ids[: args.limit]
    if args.offline:
        svc = IncidentService.in_memory(build_models(s), build_embedder(s), settings=s)
        await index_runbooks(svc.repo, svc.embedder, s.runbooks_dir)
    else:
        svc = await IncidentService.create(s)
    config = {"run_id": str(uuid.uuid4()), "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "git_commit": _git_commit(), "dataset_version": read_manifest(s.scenarios_dir, args.split)["dataset_version"],
              "split": "custom" if args.scenarios else args.split, "archs": args.arch, "scenarios": ids,
              "agent_model": s.agent_model, "fast_model": s.fast_model, "temperature": s.llm_temperature,
              "max_rounds": s.max_investigation_rounds, "tool_budget_per_specialist": s.max_tool_calls_per_specialist,
              "confidence_threshold": s.confidence_threshold, "history": args.history,
              "storage": "in-memory" if args.offline else "PostgreSQL", "tool_backend": s.tool_backend,
              "hardware": _hardware(), "timeout_s": args.timeout}
    results: list[dict] = []
    try:
        for arch in args.arch:
            for n, sid in enumerate(ids, 1):
                r = await run_one(svc, arch, sid, args.timeout)
                log.info("[%s %d/%d] %s -> %s status=%s rc=%s outcome_ok=%s %.1fs", arch, n, len(ids), sid,
                         r.get("predicted_category", r["outcome"]), r.get("final_status"),
                         r["root_cause_correct"], r["correct_outcome"], r["latency_s"])
                results.append(r)

        def cost(r):
            return (r.get("input_tokens", 0) / 1000 * s.cost_per_1k_input_tokens
                    + r.get("output_tokens", 0) / 1000 * s.cost_per_1k_output_tokens)

        summaries = {a: summarize([r for r in results if r["arch"] == a], cost) for a in args.arch}
        await svc.repo.save_eval_run(config["run_id"], config, summaries, results)
    finally:
        await svc.close()

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    payload = json.dumps({"config": config, "summaries": summaries, "results": results}, indent=1, default=str)
    (RESULTS_DIR / f"bench-{stamp}.json").write_text(payload, encoding="utf-8", newline="\n")
    md = to_markdown(config, summaries, results)
    (RESULTS_DIR / f"bench-{stamp}.md").write_text(md, encoding="utf-8", newline="\n")
    print(md)
    print(f"saved eval/results/bench-{stamp}.json and .md")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=list(SPLIT_MANIFEST), default="test")
    ap.add_argument("--scenarios", nargs="*", help="explicit scenario ids (overrides --split)")
    ap.add_argument("--arch", nargs="+", choices=ARCHS, default=["multi_agent"])
    ap.add_argument("--history", choices=["none", "live"], default="none",
                    help="none = past-incident retrieval disabled (clean benchmark)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--timeout", type=float, default=600.0, help="per-incident timeout in seconds")
    ap.add_argument("--offline", action="store_true", help="in-memory repo + checkpointer")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main(ap.parse_args()), loop_factory=selector_loop_factory)
