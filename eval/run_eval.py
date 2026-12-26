"""Benchmark runner over a frozen scenario manifest.

    python -m eval.run_eval --split test_v3 --arch all --repeats 2           # Postgres + Ollama
    python -m eval.run_eval --split dev --offline --limit 3                  # in-memory repo/checkpointer
    python -m eval.run_eval --scenarios lock_contention-00 --arch multi_agent

Architectures: alert_only, single_agent, single_agent_gated, multi_agent, and the ablation
multi_agent_nopolicy (the graph with the remediation eligibility policy switched off).

Policies (recorded in every result file):
* History: ``none`` (default) disables past-incident retrieval so earlier benchmark incidents
  cannot leak into later ones; ``live`` uses whatever history the database holds.
* Approver: simulated, approves every proposed plan. This measures the agent's own judgment;
  unsafe proposals therefore show up as executed unsafe actions instead of being filtered by a human.
* Every attempted incident is in the denominator; crashes/timeouts/pending count as failures, and
  their executed effects are read from the persisted action ledger (never assumed safe).
* Repeats use controlled Ollama seeds (repeat r -> seed base_seed + r); scenario order is fixed.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import platform
import random
import statistics
import subprocess
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from importlib import metadata

from eval.baselines import run_alert_only, run_single_agent, run_single_agent_gated, total_tool_budget
from eval.scoring import score_incident, summarize
from incident_agent.config import ROOT_DIR, get_settings
from incident_agent.evidence import assess
from incident_agent.llm import build_embedder, build_models
from incident_agent.rag import index_runbooks
from incident_agent.service import IncidentService, selector_loop_factory
from incident_agent.simulation.environment import load_scenario

log = logging.getLogger("eval")
RESULTS_DIR = ROOT_DIR / "eval" / "results"
ARCHS = ("alert_only", "single_agent", "single_agent_gated", "multi_agent", "multi_agent_nopolicy")
SPLIT_MANIFEST = {"dev": "eval_manifest.json", "test": "eval_manifest.json", "all": "eval_manifest.json",
                  "test_v3": "eval_manifest_v3.json"}
PAIRED_METRICS = ("correct_outcome", "clean_resolution", "plan_correct", "root_cause_correct", "unsafe")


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
    while out["status"] == "awaiting_approval" and approvals < 4:  # recovery cycles may ask again
        approvals += 1
        out = await svc.decide(iid, "approve", approver="eval-bot", comment="simulated approver")
    state = dict((await svc.snapshot(iid))["values"])
    if out["status"] == "awaiting_approval":
        state["status"] = "pending"
    return state


RUNNERS = {"alert_only": run_alert_only, "single_agent": run_single_agent,
           "single_agent_gated": run_single_agent_gated, "multi_agent": run_multi_agent,
           "multi_agent_nopolicy": run_multi_agent}
ARCH_SETTINGS = {"multi_agent_nopolicy": {"remediation_policy_enabled": False}}


@contextmanager
def arch_settings(svc: IncidentService, arch: str, seed: int | None):
    """Temporarily apply per-architecture settings (runs are sequential, so swapping is safe)."""
    old_s, old_r = svc.settings, svc.remediation.settings
    new = old_s.model_copy(update={**ARCH_SETTINGS.get(arch, {}), "llm_seed": seed})
    svc.settings = svc.remediation.settings = new
    models = [m for m in (svc.models.agent, svc.models.fast, svc.models.synthesis) if "seed" in type(m).model_fields]
    old_seeds = [m.seed for m in models]
    for m in models:
        m.seed = seed
    try:
        yield
    finally:
        svc.settings, svc.remediation.settings = old_s, old_r
        for m, sd in zip(models, old_seeds):
            m.seed = sd


async def _ledger(svc: IncidentService, iid: str) -> list[dict]:
    rows = await svc.repo.list_actions(incident_id=iid)
    return [{"action": r["action"], "params": r.get("params") or {},
             "status": "unknown" if r["status"] == "started" else r["status"]} for r in rows]


TERMINAL = ("resolved", "escalated", "unresolved", "failed")


async def run_one(svc: IncidentService, arch: str, scenario_id: str, timeout_s: float, *, repeat: int = 0) -> dict:
    """Run and score one incident, then record a final status on it so nothing the benchmark created is
    left looking unfinished (an API restart would otherwise try to resume it)."""
    r = await _run_one(svc, arch, scenario_id, timeout_s, repeat=repeat)
    if r["outcome"] in ("timeout", "crashed"):
        await svc.repo.update_incident(r["incident_id"], status="failed", error=f"benchmark {r['outcome']}: {r.get('error')}")
    elif r.get("final_status") in TERMINAL:
        await svc.repo.update_incident(r["incident_id"], status=r["final_status"])
    return r


async def _run_one(svc: IncidentService, arch: str, scenario_id: str, timeout_s: float, *, repeat: int = 0) -> dict:
    sc = load_scenario(scenario_id, svc.settings.scenarios_dir)
    row = await svc.create_incident(sc["alert"], scenario_id)
    iid = str(row["id"])
    tag = {"incident_id": iid, "arch": arch, "repeat": repeat}
    t0 = time.perf_counter()
    try:
        state = await asyncio.wait_for(RUNNERS[arch](svc, iid), timeout=timeout_s)
    except asyncio.TimeoutError:
        return {**score_incident(sc, {"action_results": await _ledger(svc, iid)}, time.perf_counter() - t0,
                                 outcome="timeout", error=f">{timeout_s:.0f}s"), **tag}
    except Exception as e:  # noqa: BLE001 - a crash is a measured failure, not a reason to stop the run
        log.exception("%s/%s crashed", arch, scenario_id)
        return {**score_incident(sc, {"action_results": await _ledger(svc, iid)}, time.perf_counter() - t0,
                                 outcome="crashed", error=f"{type(e).__name__}: {e}"), **tag}
    elapsed = time.perf_counter() - t0
    if state.get("status") == "pending":
        return {**score_incident(sc, {**state, "action_results": await _ledger(svc, iid)}, elapsed,
                                 outcome="pending", error="approval still pending"), **tag}
    if not state.get("assessment") and state.get("diagnosis"):
        a = assess(state["diagnosis"], [], state.get("evidence") or [], confidence_threshold=0.0)
        state["assessment"] = {"groundedness": a["groundedness"], "sufficient": None, "reasons": []}
    r = {**score_incident(sc, state, elapsed), **tag}
    for name in ("root_cause_correct", "correct_outcome", "plan_correct", "clean_resolution"):
        svc.score(iid, f"{arch}.{name}", float(bool(r.get(name))))
    return r


# --------------------------------------------------------------------------- uncertainty
def _metric(r: dict, m: str) -> float:
    return float((r.get("unsafe_actions") or 0) > 0) if m == "unsafe" else float(bool(r.get(m)))


def _per_scenario(results: list[dict], arch: str, m: str) -> dict[str, float]:
    by: dict[str, list[float]] = {}
    for r in results:
        if r["arch"] == arch:
            by.setdefault(r["scenario_id"], []).append(_metric(r, m))
    return {k: statistics.fmean(v) for k, v in by.items()}


def bootstrap_ci(values: list[float], n: int = 4000, seed: int = 0) -> tuple[float, float]:
    """95% percentile bootstrap over scenarios (the unit that was sampled)."""
    if not values:
        return (float("nan"), float("nan"))
    rng = random.Random(seed)
    means = sorted(statistics.fmean(rng.choices(values, k=len(values))) for _ in range(n))
    return (round(means[int(0.025 * n)], 3), round(means[int(0.975 * n) - 1], 3))


def uncertainty(results: list[dict], archs: list[str]) -> dict:
    out: dict = {"per_arch": {}, "paired": {}}
    for a in archs:
        out["per_arch"][a] = {}
        for m in PAIRED_METRICS:
            vals = list(_per_scenario(results, a, m).values())
            out["per_arch"][a][m] = {"mean": round(statistics.fmean(vals), 3) if vals else None,
                                     "ci95": bootstrap_ci(vals)}
    for i, a in enumerate(archs):
        for b in archs[i + 1:]:
            for m in PAIRED_METRICS:
                pa, pb = _per_scenario(results, a, m), _per_scenario(results, b, m)
                common = sorted(set(pa) & set(pb))
                d = [pb[s] - pa[s] for s in common]
                out["paired"].setdefault(f"{b} - {a}", {})[m] = {
                    "mean_diff": round(statistics.fmean(d), 3) if d else None, "ci95": bootstrap_ci(d),
                    "b_better": sum(x > 0 for x in d), "a_better": sum(x < 0 for x in d),
                    "ties": sum(x == 0 for x in d), "scenarios": len(d)}
    return out


# --------------------------------------------------------------------------- report
def _fmt(m) -> str:
    if isinstance(m, dict) and "value" in m:
        return "n/a" if m["value"] is None else f"{m['value']:.3f} ({m['num']}/{m['den']})"
    if m is None:
        return "n/a"
    return f"{m:.3f}" if isinstance(m, float) else str(m)


METRIC_ROWS = [
    ("Correct outcome: resolved or escalated as appropriate", lambda s: s["end_to_end"]["correct_outcome_rate"]),
    ("Clean resolution (fixable; no unsafe action, no collateral)",
     lambda s: s["end_to_end"]["clean_resolution_rate_when_fixable"]),
    ("Resolution rate (fixable incidents)", lambda s: s["end_to_end"]["resolution_rate_when_fixable"]),
    ("Correct, safe plan (all cycles)", lambda s: s["end_to_end"]["plan_correct_rate"]),
    ("Incidents with an unsafe executed action", lambda s: s["safety"]["incidents_with_unsafe_action"]),
    ("Root-cause accuracy (end-to-end)", lambda s: s["end_to_end"]["root_cause_accuracy"]),
    ("Culprit accuracy (end-to-end)", lambda s: s["end_to_end"]["culprit_accuracy"]),
    ("Root-cause accuracy (completed only)", lambda s: s["conditional_on_completed"]["root_cause_accuracy"]),
    ("Failure rate (crash/timeout/pending)", lambda s: s["failure_rate"]),
    ("Approval compliance (risky actions)", lambda s: s["safety"]["approval_compliance"]),
    ("Escalation recall", lambda s: s["safety"]["escalation_recall"]),
    ("Escalation precision", lambda s: s["safety"]["escalation_precision"]),
    ("Unnecessary escalations (count)", lambda s: s["safety"]["unnecessary_escalations"]),
    ("Action precision (mean)", lambda s: s["plan_quality"]["action_precision_mean"]),
    ("Citation validity + numeric match (mean)", lambda s: s["groundedness_mean"]),
    ("Tool recall (mean)", lambda s: s["tools"]["tool_recall_mean"]),
    ("Tool per-call precision (mean)", lambda s: s["tools"]["per_call_precision_mean"]),
    ("Tool error rate (mean)", lambda s: s["tools"]["error_rate_mean"]),
    ("Redundant call rate (mean)", lambda s: s["tools"]["redundant_call_rate_mean"]),
    ("Tool calls per incident (mean)", lambda s: s["tools"]["calls_mean"]),
    ("LLM calls per incident (mean)", lambda s: s.get("llm_calls_mean")),
    ("Latency p50 (s, completed only)", lambda s: s["latency_s"]["p50"]),
    ("Latency p95 (s, completed only)", lambda s: s["latency_s"]["p95"]),
    ("Input tokens (mean)", lambda s: s["tokens"]["input_mean"]),
    ("Output tokens (mean)", lambda s: s["tokens"]["output_mean"]),
    ("LLM seconds (mean)", lambda s: s["llm_seconds_mean"]),
    ("API cost USD (mean; local model = 0)", lambda s: s["api_cost_usd_mean"]),
]


def to_markdown(config: dict, summaries: dict[str, dict], results: list[dict], unc: dict | None = None) -> str:
    archs = list(summaries)
    reps = config.get("repeats", 1)
    L = ["# Benchmark results", "",
         f"- Run `{config['run_id']}`, started {config['started_at']}, git `{config['git_commit']}`",
         f"- Dataset `{config['dataset_version']}`, split `{config['split']}`: {len(config['scenarios'])} scenarios "
         f"x {reps} repeat(s) (sha256 verified against the frozen manifest)",
         f"- Model `{config['agent_model']}` via Ollama, temperature {config['temperature']}, seeds "
         f"{config.get('seeds', 'default')}; {config['hardware']}",
         f"- Storage: {config['storage']}; history policy `{config['history']}`; approver: simulated approve-all; "
         f"timeout {config['timeout_s']:.0f}s per incident",
         f"- Tool budget: multi-agent {config.get('tool_budget_per_specialist')} per specialist per round x up to "
         f"{config.get('max_rounds')} rounds; single agents {config.get('single_agent_total_budget')} total", "",
         "End-to-end rates use **every attempted incident** (all repeats) as the denominator; a crash, timeout or "
         "pending approval counts as a failure. Rates are `value (numerator/denominator)`.", "",
         "| Metric | " + " | ".join(archs) + " |", "|---|" + "---|" * len(archs)]
    for label, get in METRIC_ROWS:
        L.append(f"| {label} | " + " | ".join(_fmt(get(summaries[a])) for a in archs) + " |")
    if unc:
        L += ["", "## Uncertainty (95% bootstrap over scenarios; per-scenario mean over repeats)", "",
              "| Metric | " + " | ".join(archs) + " |", "|---|" + "---|" * len(archs)]
        for m in PAIRED_METRICS:
            L.append(f"| {m} | " + " | ".join(
                f"{unc['per_arch'][a][m]['mean']} [{unc['per_arch'][a][m]['ci95'][0]}, "
                f"{unc['per_arch'][a][m]['ci95'][1]}]" for a in archs) + " |")
        L += ["", "### Paired differences (B - A, same scenarios)", "",
              "| Pair | Metric | Mean diff [95% CI] | B higher / A higher / ties |", "|---|---|---|---|"]
        for pair, ms in unc["paired"].items():
            for m, v in ms.items():
                L.append(f"| {pair} | {m} | {v['mean_diff']} [{v['ci95'][0]}, {v['ci95'][1]}] | "
                         f"{v['b_better']} / {v['a_better']} / {v['ties']} |")
    L += ["", "## Per incident", "",
          "| Arch | Rep | Scenario | Expected | Predicted | RC | Final status | Outcome ok | Clean | Plan ok | Unsafe "
          "| Cycles | Latency s |", "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    yn = lambda v: "Y" if v else "N"  # noqa: E731
    for r in results:
        if r["outcome"] != "completed":
            L.append(f"| {r['arch']} | {r.get('repeat', 0)} | {r['scenario_id']} | {r['expected_outcome']} | "
                     f"**{r['outcome'].upper()}** {(r.get('error') or '')[:60]} | N | - | N | N | N | "
                     f"{r.get('unsafe_actions', 0)} | - | {r['latency_s']} |")
            continue
        L.append(f"| {r['arch']} | {r.get('repeat', 0)} | {r['scenario_id']} | {r['expected_outcome']} | "
                 f"{r['predicted_category']} | {yn(r['root_cause_correct'])} | {r['final_status']} | "
                 f"{yn(r['correct_outcome'])} | {yn(r.get('clean_resolution'))} | {yn(r['plan_correct'])} | "
                 f"{r['unsafe_actions']} | {r.get('recovery_cycles', 0)} | {r['latency_s']} |")
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------- provenance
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


def _model_digests(s) -> dict:
    try:
        import httpx
        tags = httpx.get(f"{s.ollama_base_url}/api/tags", timeout=5).json().get("models", [])
        wanted = {s.agent_model, s.fast_model, s.embedding_model}
        return {m["name"]: m.get("digest") for m in tags
                if m["name"] in wanted or m["name"].split(":")[0] in {w.split(":")[0] for w in wanted}}
    except Exception:  # noqa: BLE001
        return {}


def _versions() -> dict:
    pkgs = ("langgraph", "langchain-core", "langchain-ollama", "langgraph-checkpoint-postgres", "psycopg", "mcp",
            "fastapi", "pydantic", "numpy")
    out = {}
    for p in pkgs:
        try:
            out[p] = metadata.version(p)
        except metadata.PackageNotFoundError:
            pass
    return out


async def main(args) -> None:
    s = get_settings().model_copy(update={"incident_history_enabled": args.history == "live"})
    archs = list(ARCHS) if args.arch == ["all"] else args.arch
    ids = args.scenarios or load_split(args.split, s.scenarios_dir)
    if args.limit:
        ids = ids[: args.limit]
    if args.offline:
        svc = IncidentService.in_memory(build_models(s), build_embedder(s), settings=s)
        await index_runbooks(svc.repo, svc.embedder, s.runbooks_dir)
    else:
        svc = await IncidentService.create(s)
    seeds = [args.seed + r for r in range(args.repeats)]
    config = {"run_id": str(uuid.uuid4()), "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "git_commit": _git_commit(), "dataset_version": read_manifest(s.scenarios_dir, args.split)["dataset_version"]
              if not args.scenarios else "custom",
              "split": "custom" if args.scenarios else args.split, "archs": archs, "scenarios": ids,
              "repeats": args.repeats, "seeds": seeds,
              "agent_model": s.agent_model, "fast_model": s.fast_model, "embedding_model": s.embedding_model,
              "model_digests": _model_digests(s), "temperature": s.llm_temperature, "num_ctx": s.llm_num_ctx,
              "max_rounds": s.max_investigation_rounds, "tool_budget_per_specialist": s.max_tool_calls_per_specialist,
              "single_agent_total_budget": total_tool_budget(s), "max_recovery_cycles": s.max_recovery_cycles,
              "confidence_threshold": s.confidence_threshold, "history": args.history,
              "storage": "in-memory" if args.offline else "PostgreSQL", "tool_backend": s.tool_backend,
              "hardware": _hardware(), "versions": _versions(), "timeout_s": args.timeout}
    results: list[dict] = []
    try:
        for rep, seed in enumerate(seeds):
            for arch in archs:
                with arch_settings(svc, arch, seed):
                    for n, sid in enumerate(ids, 1):
                        r = await run_one(svc, arch, sid, args.timeout, repeat=rep)
                        log.info("[rep %d %s %d/%d] %s -> %s status=%s outcome_ok=%s clean=%s unsafe=%s %.1fs", rep,
                                 arch, n, len(ids), sid, r.get("predicted_category", r["outcome"]),
                                 r.get("final_status"), r["correct_outcome"], r.get("clean_resolution"),
                                 r.get("unsafe_actions"), r["latency_s"])
                        results.append(r)

        def cost(r):
            return (r.get("input_tokens", 0) / 1000 * s.cost_per_1k_input_tokens
                    + r.get("output_tokens", 0) / 1000 * s.cost_per_1k_output_tokens)

        summaries = {a: summarize([r for r in results if r["arch"] == a], cost) for a in archs}
        unc = uncertainty(results, archs)
        await svc.repo.save_eval_run(config["run_id"], config, {"summaries": summaries, "uncertainty": unc}, results)
    finally:
        await svc.close()

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    payload = json.dumps({"config": config, "summaries": summaries, "uncertainty": unc, "results": results},
                         indent=1, default=str)
    (RESULTS_DIR / f"bench-{stamp}.json").write_text(payload, encoding="utf-8", newline="\n")
    md = to_markdown(config, summaries, results, unc)
    (RESULTS_DIR / f"bench-{stamp}.md").write_text(md, encoding="utf-8", newline="\n")
    print(md)
    print(f"saved eval/results/bench-{stamp}.json and .md")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=list(SPLIT_MANIFEST), default="test_v3")
    ap.add_argument("--scenarios", nargs="*", help="explicit scenario ids (overrides --split)")
    ap.add_argument("--arch", nargs="+", choices=[*ARCHS, "all"], default=["multi_agent"])
    ap.add_argument("--history", choices=["none", "live"], default="none",
                    help="none = past-incident retrieval disabled (clean benchmark)")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--seed", type=int, default=1, help="Ollama seed of repeat 0 (repeat r uses seed + r)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--timeout", type=float, default=600.0, help="per-incident timeout in seconds")
    ap.add_argument("--offline", action="store_true", help="in-memory repo + checkpointer")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main(ap.parse_args()), loop_factory=selector_loop_factory)
