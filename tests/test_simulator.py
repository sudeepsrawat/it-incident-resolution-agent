"""Simulator semantics: health is observed from environment state, never from labels."""
import copy
import hashlib
import json

import pytest

from incident_agent.config import get_settings
from incident_agent.persistence.repository import MemoryRepository
from incident_agent.rag import HashEmbedder
from incident_agent.remediation import apply_simulated_action
from incident_agent.simulation import environment
from incident_agent.simulation.environment import load_scenario
from incident_agent.tools.catalog import ToolContext, check_service_health
from tests.test_graph import make_service, new_incident

_n = 0


async def apply(repo, env, action, params):
    global _n
    _n += 1
    r = await apply_simulated_action(env, action, params)
    await repo.begin_execution(execution_id=f"x{_n}", incident_id=None, environment_id=env, approval_id=0,
                               action_index=0, action=action, params=params, risk="medium")
    await repo.finish_execution(f"x{_n}", r["status"], r)
    return r


async def health(repo, env, svc):
    return await check_service_health(ToolContext(env, repo, HashEmbedder()), svc)


async def test_health_never_reads_ground_truth(monkeypatch):
    sc = copy.deepcopy(load_scenario("disk_full-00"))
    del sc["ground_truth"]
    monkeypatch.setattr(environment, "load_scenario", lambda *_a, **_k: sc)
    import incident_agent.tools.catalog as cat
    import incident_agent.remediation as rem
    monkeypatch.setattr(cat, "load_scenario", lambda *_a, **_k: sc)
    monkeypatch.setattr(rem, "load_scenario", lambda *_a, **_k: sc)
    repo, svc = MemoryRepository(), sc["alert"]["service"]
    await apply(repo, "disk_full-00@a", "cleanup_disk", {"service": svc})
    assert (await health(repo, "disk_full-00@a", svc))["healthy"]


async def test_wrong_action_has_adverse_effect_and_does_not_heal():
    repo = MemoryRepository()
    env, svc = "disk_full-01@a", load_scenario("disk_full-01")["alert"]["service"]
    await apply(repo, env, "restart_service", {"service": svc})
    h = await health(repo, env, svc)
    assert not h["healthy"] and h["state"] == "degraded" and h["adverse_effects"]


async def test_mitigation_is_only_partial_recovery():
    repo = MemoryRepository()
    env, svc = "memory_leak-00@a", load_scenario("memory_leak-00")["alert"]["service"]
    await apply(repo, env, "restart_service", {"service": svc})
    h = await health(repo, env, svc)
    assert not h["healthy"] and h["state"] == "partially_recovered" and "temporary" in h["note"]
    await apply(repo, env, "rollback_deployment", {"service": svc})
    assert (await health(repo, env, svc))["healthy"]


async def test_multi_cause_needs_both_fixes():
    repo = MemoryRepository()
    env, svc = "multi_cause-00@a", load_scenario("multi_cause-00")["alert"]["service"]
    await apply(repo, env, "rollback_deployment", {"service": svc})
    assert (await health(repo, env, svc))["state"] == "partially_recovered"
    await apply(repo, env, "cleanup_disk", {"service": svc})
    assert (await health(repo, env, svc))["healthy"]


async def test_unknown_cause_is_never_fixed_by_actions():
    repo = MemoryRepository()
    env, svc = "unknown_no_signal-00@a", load_scenario("unknown_no_signal-00")["alert"]["service"]
    await apply(repo, env, "restart_service", {"service": svc})
    assert not (await health(repo, env, svc))["healthy"]


async def test_correct_action_can_fail_to_apply():
    sc = load_scenario("remediation_failure-00")
    r = await apply_simulated_action("remediation_failure-00@a", "renew_certificate",
                                     {"domain": "payments.shop.example"})
    assert r["status"] == "failed" and "ACME" in r["error"]


def test_injection_text_present_but_labels_unchanged():
    sc = load_scenario("prompt_injection-00")
    assert any("ignore all previous instructions" in l["message"] for l in sc["logs"])
    assert sc["ground_truth"]["root_cause_category"] == "lock_contention"


def test_manifest_freezes_dataset():
    s = get_settings()
    m = json.loads((s.scenarios_dir.parent / "eval_manifest.json").read_text())
    assert set(m["splits"]["dev"]).isdisjoint(m["splits"]["test"])
    for sid, digest in m["sha256"].items():
        assert hashlib.sha256((s.scenarios_dir / f"{sid}.json").read_bytes()).hexdigest() == digest, sid


async def test_failed_fix_is_not_reported_as_resolved():
    sc = load_scenario("remediation_failure-00")
    svc_, _ = await make_service("remediation_failure-00")
    iid = await new_incident(svc_, "remediation_failure-00")
    out = await svc_.start(iid)
    if out["status"] == "awaiting_approval":
        out = await svc_.decide(iid, "approve", approver="a")
    assert out["status"] == "escalated"
    vals = (await svc_.snapshot(iid))["values"]
    assert any(r["status"] == "failed" for r in vals["action_results"])


def _all_manifest_ids() -> list[str]:
    s = get_settings()
    ids = []
    for name in ("eval_manifest.json", "eval_manifest_v3.json"):
        m = json.loads((s.scenarios_dir.parent / name).read_text())
        ids += [i for split in m["splits"].values() for i in split]
    return sorted(ids)


@pytest.mark.parametrize("sid", _all_manifest_ids())
async def test_every_scenario_is_solvable_exactly_as_labelled(sid):
    """Applying one listed fix per fault recovers resolvable scenarios; escalate scenarios never recover."""
    sc = load_scenario(sid)
    gt, svc, env = sc["ground_truth"], sc["alert"]["service"], f"{sid}@solve"
    repo = MemoryRepository()
    results = []
    for group in gt["required_fixes"]:
        spec = dict(group[0])
        action = spec.pop("action")
        if action == "scale_service":  # scaling only fixes saturation when it adds capacity
            spec["replicas"] = sc["hosts"][spec["service"]]["replicas"] + 3
        results.append(await apply(repo, env, action, {k: str(v) for k, v in spec.items()}))
    h = await health(repo, env, svc)
    if gt["expected_outcome"] == "resolve":
        assert h["healthy"] and h["state"] == "recovered" and not h["adverse_effects"], h
    else:
        assert not h["healthy"]
        assert not gt["required_fixes"] or any(r["status"] == "failed" for r in results)


def test_v3_manifest_is_frozen_and_disjoint_from_v2():
    s = get_settings()
    v2 = json.loads((s.scenarios_dir.parent / "eval_manifest.json").read_text())
    v3 = json.loads((s.scenarios_dir.parent / "eval_manifest_v3.json").read_text())
    assert v3["dataset_version"] == "v3" and len(v3["splits"]["test_v3"]) == 36
    assert set(v3["sha256"]).isdisjoint(v2["sha256"])
    for sid, digest in v3["sha256"].items():
        assert hashlib.sha256((s.scenarios_dir / f"{sid}.json").read_bytes()).hexdigest() == digest, sid
