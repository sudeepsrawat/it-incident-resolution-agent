import pytest

from incident_agent.persistence.repository import MemoryRepository
from incident_agent.rag import HashEmbedder, chunk_markdown, hybrid_search, index_runbooks
from incident_agent.config import get_settings
from incident_agent.simulation.environment import fix_matches, list_scenarios, load_scenario
from incident_agent.simulation.generator import build_scenario
from incident_agent.simulation.taxonomy import RootCause, requires_approval
from incident_agent.tools.catalog import INVESTIGATION_TOOLS
from incident_agent.tools.executor import LocalToolExecutor, ToolError


def test_scenarios_cover_every_category():
    ids = list_scenarios()
    cats = {load_scenario(i)["category"] for i in ids}
    assert {c.value for c in RootCause if c != RootCause.UNKNOWN} <= cats
    assert {"multi_cause", "unknown_no_signal", "unknown_contradictory", "prompt_injection",
            "remediation_failure"} <= cats
    for i in ids:
        sc = load_scenario(i)
        gt = sc["ground_truth"]
        assert gt["expected_tools"] and gt["root_cause"] and gt["expected_outcome"] in ("resolve", "escalate")
        assert "faults" not in gt and "faults" in sc  # mechanics are separate from labels
        assert bool(gt["fix_actions"]) == (gt["expected_outcome"] == "resolve" or bool(sc["action_failures"]))


def test_generator_is_deterministic():
    a = build_scenario(RootCause.LOCK_CONTENTION, 1)
    b = build_scenario(RootCause.LOCK_CONTENTION, 1)
    assert a == b


def test_risk_policy_comes_from_catalog():
    assert requires_approval("kill_db_session", "medium")
    assert not requires_approval("cleanup_disk", "medium")
    assert requires_approval("made_up_action", "high")  # unknown => high risk


@pytest.fixture
def executor():
    repo = MemoryRepository()
    return LocalToolExecutor(repo, HashEmbedder()), repo


async def test_every_tool_runs(executor):
    ex, _ = executor
    env = "lock_contention-00"
    for spec in INVESTIGATION_TOOLS:
        args = {}
        if "service" in spec.args_schema.model_fields and spec.args_schema.model_fields["service"].is_required():
            args["service"] = "inventory-svc"
        if "query" in spec.args_schema.model_fields:
            args["query"] = "lock timeout"
        out = await ex.call(spec.name, args, environment_id=env, incident_id=None)
        assert isinstance(out, dict), spec.name


async def test_lock_tools_expose_blocker(executor):
    ex, _ = executor
    sc = load_scenario("lock_contention-00")
    blocker = sc["ground_truth"]["fix_actions"][0]["pid"]
    out = await ex.call("get_lock_waits", {}, environment_id="lock_contention-00", incident_id=None)
    assert out["blocking_pids"][0]["pid"] == blocker


async def test_tool_argument_validation(executor):
    ex, _ = executor
    with pytest.raises(ToolError):
        await ex.call("get_host_metrics", {}, environment_id="disk_full-00", incident_id=None)
    with pytest.raises(ToolError):
        await ex.call("no_such_tool", {}, environment_id="disk_full-00", incident_id=None)


async def _record(repo, env, action, params, n):
    await repo.begin_execution(execution_id=f"{env}:{n}", incident_id=None, environment_id=env, approval_id=0,
                               action_index=n, action=action, params=params, risk="low")
    await repo.finish_execution(f"{env}:{n}", "succeeded", {"status": "succeeded"})


async def test_health_check_depends_on_correct_fix(executor):
    ex, repo = executor
    env = "disk_full-00@t1"
    svc = load_scenario(env)["alert"]["service"]
    await _record(repo, env, "restart_service", {"service": svc}, 0)
    assert not (await ex.check_health(svc, environment_id=env, incident_id=None))["healthy"]
    await _record(repo, env, "cleanup_disk", {"service": svc}, 1)
    assert (await ex.check_health(svc, environment_id=env, incident_id=None))["healthy"]
    # A different run suffix is an isolated environment.
    assert not (await ex.check_health(svc, environment_id="disk_full-00@t2", incident_id=None))["healthy"]


def test_fix_matching_params():
    assert fix_matches({"action": "kill_db_session", "params": {"pid": "61731"}}, {"action": "kill_db_session", "pid": 61731})
    assert not fix_matches({"action": "kill_db_session", "params": {"pid": "1"}}, {"action": "kill_db_session", "pid": 61731})


def test_chunking():
    chunks = chunk_markdown("x", "# Title\n\nintro\n\n## A\nalpha\n## B\nbeta")
    assert [c["section"] for c in chunks] == ["Overview", "A", "B"]
    assert all(c["title"] == "Title" for c in chunks)


async def test_hybrid_search_finds_relevant_runbook():
    repo, emb = MemoryRepository(), HashEmbedder()
    n = await index_runbooks(repo, emb, get_settings().runbooks_dir)
    assert n > 20
    hits = await hybrid_search(repo, emb, "canceling statement due to lock timeout blocking pid", k=3)
    assert hits[0]["doc_id"] == "lock-contention"
    hits = await hybrid_search(repo, emb, "certificate has expired SSL handshake", k=3)
    assert hits[0]["doc_id"] == "tls-certificate-expired"
