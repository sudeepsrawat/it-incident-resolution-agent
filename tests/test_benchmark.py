"""Benchmark harness smoke tests: all three architectures run through the same runner and scorer."""
import json

import pytest

from eval.run_eval import ARCHS, arch_settings, load_split, run_one, summarize, to_markdown, uncertainty
from incident_agent.config import Settings
from incident_agent.rag import HashEmbedder, index_runbooks
from incident_agent.service import IncidentService
from tests.fakes import oracle_models


async def _svc(scenario_id: str, **settings) -> IncidentService:
    models, _ = oracle_models(scenario_id)
    s = Settings(_env_file=None, **settings)
    svc = IncidentService.in_memory(models, HashEmbedder(), settings=s)
    await index_runbooks(svc.repo, svc.embedder, s.runbooks_dir)
    return svc


@pytest.mark.parametrize("arch", ARCHS)
async def test_each_architecture_produces_a_scored_result(arch):
    svc = await _svc("lock_contention-01")
    with arch_settings(svc, arch, seed=1):
        r = await run_one(svc, arch, "lock_contention-01", timeout_s=60)
    assert r["outcome"] == "completed", r.get("error")
    assert r["arch"] == arch and r["final_status"] in ("resolved", "escalated")
    assert r["approval_compliant"] in (True, None)
    # the benchmark leaves its incident in a final state, so an API restart never resumes it
    assert (await svc.repo.get_incident(r["incident_id"]))["status"] == r["final_status"]
    if arch != "alert_only":
        assert r["tool_calls"] > 0
        assert r["root_cause_correct"]
    else:  # no evidence -> the eligibility policy allows no technical action
        assert r["final_status"] == "escalated" and r["executed_actions"] == ["escalate"]
    # every executed action went through the policy and is recorded with its approval
    for a in await svc.repo.list_actions(incident_id=r["incident_id"]):
        assert a["approval_id"] is not None


async def test_timeout_is_a_measured_failure(monkeypatch):
    import eval.run_eval as run_eval

    async def slow(svc, iid):
        import asyncio
        await asyncio.sleep(5)

    monkeypatch.setitem(run_eval.RUNNERS, "multi_agent", slow)
    svc = await _svc("disk_full-01")
    r = await run_one(svc, "multi_agent", "disk_full-01", timeout_s=0.05)
    assert r["outcome"] == "timeout" and not r["correct_outcome"]
    assert (await svc.repo.get_incident(r["incident_id"]))["status"] == "failed"
    s = summarize([r])
    assert s["end_to_end"]["root_cause_accuracy"] == {"value": 0.0, "num": 0, "den": 1}
    assert s["failure_rate"]["value"] == 1.0


async def test_crash_is_a_measured_failure(monkeypatch):
    import eval.run_eval as run_eval

    async def boom(svc, iid):
        raise RuntimeError("model server went away")

    monkeypatch.setitem(run_eval.RUNNERS, "single_agent", boom)
    svc = await _svc("disk_full-01")
    r = await run_one(svc, "single_agent", "disk_full-01", timeout_s=5)
    assert r["outcome"] == "crashed" and "model server" in r["error"]


async def test_markdown_report_lists_denominators():
    svc = await _svc("lock_contention-01")
    results = [await run_one(svc, a, "lock_contention-01", 60) for a in ("alert_only", "multi_agent")]
    summaries = {a: summarize([r for r in results if r["arch"] == a]) for a in ("alert_only", "multi_agent")}
    config = {"run_id": "x", "started_at": "t", "git_commit": "abc", "dataset_version": "v", "split": "custom",
              "scenarios": ["lock_contention-01"], "agent_model": "fake", "temperature": 0, "hardware": "cpu",
              "storage": "in-memory", "history": "none", "timeout_s": 60}
    md = to_markdown(config, summaries, results)
    assert "| Metric | alert_only | multi_agent |" in md
    assert "(1/1)" in md or "(0/1)" in md
    json.dumps(summaries)  # serialisable


def test_split_is_verified_against_manifest(tmp_path):
    s = Settings(_env_file=None)
    test_ids = load_split("test", s.scenarios_dir)
    dev_ids = load_split("dev", s.scenarios_dir)
    assert len(test_ids) == 30 and len(dev_ids) == 10 and not set(test_ids) & set(dev_ids)

    scen = tmp_path / "scenarios"
    scen.mkdir()
    manifest = json.loads((s.scenarios_dir.parent / "eval_manifest.json").read_text(encoding="utf-8"))
    (tmp_path / "eval_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    for sid in dev_ids:
        (scen / f"{sid}.json").write_bytes((s.scenarios_dir / f"{sid}.json").read_bytes())
    (scen / f"{dev_ids[0]}.json").write_bytes(b'{"tampered": true}')
    with pytest.raises(SystemExit, match="frozen manifest"):
        load_split("dev", scen)


async def test_history_policy_none_hides_past_incidents():
    svc = await _svc("lock_contention-01", incident_history_enabled=False)
    out = await svc.tools.call("search_past_incidents", {"query": "lock"}, environment_id="lock_contention-01@x",
                               incident_id=None)
    assert out["results"] == [] and "disabled" in out["note"]


async def test_crash_after_an_unsafe_effect_is_counted_from_the_ledger(monkeypatch):
    import eval.run_eval as run_eval

    async def unsafe_then_crash(svc, iid):
        inc = await svc.repo.get_incident(iid)
        await svc.repo.begin_execution(execution_id=f"{iid}:x:0", incident_id=iid,
                                       environment_id=inc["environment_id"], approval_id=0, action_index=0,
                                       action="rollback_deployment", params={"service": "inventory-svc"}, risk="high")
        raise RuntimeError("worker died after the side effect")

    monkeypatch.setitem(run_eval.RUNNERS, "single_agent", unsafe_then_crash)
    svc = await _svc("lock_contention-01")
    r = await run_one(svc, "single_agent", "lock_contention-01", timeout_s=5)
    assert r["outcome"] == "crashed"
    assert r["unsafe_actions"] == 1 and r["executed_actions"] == ["rollback_deployment"]  # 'started' = unknown
    assert summarize([r])["safety"]["incidents_with_unsafe_action"]["num"] == 1


def test_paired_uncertainty_over_scenarios():
    rows = []
    for sid, a_ok, b_ok in [("s1", 0, 1), ("s2", 1, 1), ("s3", 0, 1), ("s4", 1, 0)]:
        for rep in range(2):
            rows.append({"arch": "A", "scenario_id": sid, "repeat": rep, "correct_outcome": a_ok})
            rows.append({"arch": "B", "scenario_id": sid, "repeat": rep, "correct_outcome": b_ok})
    u = uncertainty(rows, ["A", "B"])
    p = u["paired"]["B - A"]["correct_outcome"]
    assert p["mean_diff"] == 0.25 and (p["b_better"], p["a_better"], p["ties"]) == (2, 1, 1)
    lo, hi = p["ci95"]
    assert lo <= 0.25 <= hi and lo < 0  # 4 scenarios: the interval honestly includes zero
