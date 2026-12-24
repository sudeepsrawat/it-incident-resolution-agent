"""Run the agent over labelled scenarios and report accuracy, tool selection, completion, latency and cost.

    python -m eval.run_eval                          # all scenarios, Postgres + Ollama
    python -m eval.run_eval --limit 5 --category lock_contention
    python -m eval.run_eval --offline                # in-memory repo/checkpointer (still uses Ollama)

The human approver is simulated: it approves every proposed action, so the
metrics measure the agent's own judgment (approve-all is the worst case for safety
and is only acceptable against the simulated environment).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import time
import uuid
from datetime import datetime
from pathlib import Path

from incident_agent.config import ROOT_DIR, get_settings
from incident_agent.llm import build_embedder, build_models
from incident_agent.rag import index_runbooks
from incident_agent.service import IncidentService, selector_loop_factory
from incident_agent.simulation.environment import list_scenarios, load_scenario
from eval.scoring import score_incident, summarize

log = logging.getLogger("eval")
RESULTS_DIR = ROOT_DIR / "eval" / "results"


async def run_one(svc: IncidentService, scenario_id: str, run_tag: str) -> dict:
    sc = load_scenario(scenario_id)
    row = await svc.create_incident(sc["alert"], f"{scenario_id}@{run_tag}")
    iid = str(row["id"])
    t0 = time.perf_counter()
    out = await svc.start(iid)
    approvals = 0
    while out["status"] == "awaiting_approval" and approvals < 3:
        approvals += 1
        out = await svc.resume_with_decision(iid, {"decision": "approve", "approver": "eval-bot",
                                                   "comment": "simulated approver"})
    elapsed = time.perf_counter() - t0
    state = (await svc.snapshot(iid))["values"]
    result = score_incident(sc, state, elapsed)
    result["incident_id"] = iid
    result["approvals_requested"] = approvals
    for name in ("root_cause_correct", "tool_recall", "task_completed", "remediation_correct"):
        svc.score(iid, name, float(result[name]))
    return result


def to_markdown(summary: dict, results: list[dict], config: dict) -> str:
    lines = ["# Evaluation report", "", f"- Run: `{config['run_id']}`  ",
             f"- Model: `{config['agent_model']}`  ", f"- Scenarios: {summary['incidents']}", "",
             "| Metric | Value |", "|---|---|"]
    for k in ("root_cause_accuracy", "culprit_accuracy", "tool_recall", "tool_precision", "remediation_accuracy",
              "task_completion_rate", "latency_p50_s", "latency_p95_s", "avg_llm_calls", "avg_input_tokens",
              "avg_output_tokens", "avg_cost_usd", "crashed"):
        lines.append(f"| {k} | {summary[k]} |")
    lines += ["", "## Per category", "", "| Category | n | Root cause correct | Completed |", "|---|---|---|---|"]
    for c, v in sorted(summary["per_category"].items()):
        lines.append(f"| {c} | {v['n']} | {v['root_cause_correct']} | {v['task_completed']} |")
    lines += ["", "## Incidents", "",
              "| Scenario | Predicted | RC | Tool recall | Fix | Done | Latency s |", "|---|---|---|---|---|---|---|"]
    for r in results:
        if "error" in r:
            lines.append(f"| {r['scenario_id']} | CRASH: {r['error'][:60]} | | | | | |")
            continue
        lines.append(f"| {r['scenario_id']} | {r['predicted_category']} | {'Y' if r['root_cause_correct'] else 'N'} | "
                     f"{r['tool_recall']:.2f} | {'Y' if r['remediation_correct'] else 'N'} | "
                     f"{'Y' if r['task_completed'] else 'N'} | {r['latency_s']} |")
    return "\n".join(lines)


async def main(args) -> None:
    s = get_settings()
    if args.offline:
        svc = IncidentService.in_memory(build_models(s), build_embedder(s), settings=s)
        await index_runbooks(svc.repo, svc.embedder, s.runbooks_dir)
    else:
        svc = await IncidentService.create(s)
    ids = list_scenarios()
    if args.category:
        ids = [i for i in ids if i.startswith(args.category)]
    if args.holdout:  # variant 0 of each category was used while tuning prompts
        ids = [i for i in ids if int(i.rsplit("-", 1)[1]) > 0]
    if args.variants:
        ids = [i for i in ids if int(i.rsplit("-", 1)[1]) < args.variants]
    if args.limit:
        ids = ids[: args.limit]
    run_id = str(uuid.uuid4())
    tag = run_id[:8]
    config = {"run_id": run_id, "agent_model": s.agent_model, "fast_model": s.fast_model,
              "tool_backend": s.tool_backend, "max_rounds": s.max_investigation_rounds,
              "confidence_threshold": s.confidence_threshold, "holdout": args.holdout,
              "offline": args.offline, "scenarios": ids}
    results = []
    try:
        for n, sid in enumerate(ids, 1):
            log.info("[%d/%d] %s", n, len(ids), sid)
            try:
                r = await run_one(svc, sid, tag)
                log.info("   predicted=%s correct=%s tool_recall=%.2f completed=%s %.1fs", r["predicted_category"],
                         r["root_cause_correct"], r["tool_recall"], r["task_completed"], r["latency_s"])
            except Exception as e:  # noqa: BLE001
                log.exception("scenario %s crashed", sid)
                r = {"scenario_id": sid, "category": load_scenario(sid)["category"], "error": str(e)}
            results.append(r)

        def cost(r):
            return (r["input_tokens"] / 1000 * s.cost_per_1k_input_tokens
                    + r["output_tokens"] / 1000 * s.cost_per_1k_output_tokens)

        summary = summarize(results, cost)
        await svc.repo.save_eval_run(run_id, config, summary, results)
    finally:
        await svc.close()

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    (RESULTS_DIR / f"eval-{stamp}.json").write_text(json.dumps({"config": config, "summary": summary,
                                                                 "results": results}, indent=1, default=str))
    md = to_markdown(summary, results, config)
    (RESULTS_DIR / f"eval-{stamp}.md").write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--category", default="")
    ap.add_argument("--variants", type=int, default=0, help="only the first N variants of each category")
    ap.add_argument("--holdout", action="store_true", help="skip variant 0 (used for prompt tuning)")
    ap.add_argument("--offline", action="store_true", help="in-memory repo + checkpointer")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main(ap.parse_args()), loop_factory=selector_loop_factory)
