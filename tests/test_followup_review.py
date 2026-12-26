"""Regression tests for the V2.1 follow-up review: parameter-exact eligibility, signed evidence,
same-component support, and post-remediation telemetry for the recovery cycle."""
from incident_agent.evidence import check_claim
from incident_agent.persistence.repository import MemoryRepository
from incident_agent.policy import eligibility
from incident_agent.rag import HashEmbedder
from incident_agent.signals import Signal, category_support
from incident_agent.tools.catalog import (ToolContext, check_certificates, get_active_queries, get_host_metrics,
                                          get_lock_waits)
from tests.test_simulator import apply, health

TRAFFIC = {"traffic_spike_cpu_saturation"}


def _traffic_signals(svc="checkout-api", replicas=3.0):
    return [Signal("cpu_saturation", svc, "L0.1", "cpu_pct.last=96"),
            Signal("load_increase", svc, "L0.1", "rps 400->1800"),
            Signal("replicas", svc, "L0.1", f"replicas={replicas:g}", value=replicas)]


# ---------------------------------------------------------------- P0: parameter-exact eligibility
def test_scaling_must_add_capacity():
    sig = _traffic_signals()
    for target in ("1", "2", "3"):
        v = eligibility("scale_service", {"service": "checkout-api", "replicas": target}, TRAFFIC, sig)
        assert not v.ok and "does not add capacity" in v.reason, target
    assert eligibility("scale_service", {"service": "checkout-api", "replicas": "6"}, TRAFFIC, sig).ok


def test_scaling_needs_the_observed_replica_count_of_that_service():
    sig = [s for s in _traffic_signals() if s.kind != "replicas"]
    v = eligibility("scale_service", {"service": "checkout-api", "replicas": "6"}, TRAFFIC, sig)
    assert not v.ok and "replica count" in v.reason
    other = _traffic_signals()[:2] + [Signal("replicas", "orders-api", "L0.2", "replicas=1", value=1.0)]
    assert not eligibility("scale_service", {"service": "checkout-api", "replicas": "6"}, TRAFFIC, other).ok


def test_circuit_breaker_only_for_the_degraded_dependency():
    causes = {"upstream_dependency_failure"}
    sig = [Signal("dependency_degraded", "stripe-gateway", "L0.3", "stripe-gateway status=degraded")]
    healthy = eligibility("enable_circuit_breaker", {"service": "checkout-api", "dependency": "sms-provider"},
                          causes, sig)
    assert not healthy.ok and "sms-provider" in healthy.reason
    assert eligibility("enable_circuit_breaker", {"service": "checkout-api", "dependency": "stripe-gateway"},
                       causes, sig).ok


# ---------------------------------------------------------------- P0: signed numeric evidence
CERT = {"id": "L0.4", "result": {"certificates": [{"domain": "api.shop.example", "days_remaining": -0.02,
                                                   "status": "EXPIRED"}]}}


def test_typed_values_compare_signed():
    wrong = check_claim({"observation": "cert check", "field": "certificates[0].days_remaining", "value": "0.02"}, CERT)
    assert wrong and "not '0.02'" in wrong[0]
    assert check_claim({"observation": "cert check", "field": "certificates[0].days_remaining",
                        "value": "-0.02"}, CERT) == []


def test_magnitude_matching_only_where_the_prose_carries_the_sign():
    assert check_claim({"observation": "api.shop.example expired 0.02 days ago"}, CERT) == []
    assert check_claim({"observation": "days_remaining is -0.02"}, CERT) == []
    assert check_claim({"observation": "api.shop.example has 0.02 days remaining"}, CERT)   # sign dropped
    assert check_claim({"observation": "expired 0.5 days ago"}, CERT)                       # wrong magnitude


def test_dates_are_not_read_as_negative_numbers():
    rec = {"id": "L0.5", "result": {"deployed_at": "2026-12-01T16:00:00+00:00", "version": "v4.2.6"}}
    assert check_claim({"observation": "deployed at 2026-12-01 16:00"}, rec) == []


# ---------------------------------------------------------------- P1: same component
def test_traffic_spike_needs_saturation_and_load_on_the_same_service():
    split = [Signal("cpu_saturation", "orders-api", "L0.1", "cpu"), Signal("load_increase", "checkout-api", "L0.2", "rps")]
    assert category_support("traffic_spike_cpu_saturation", split) == []
    same = split + [Signal("load_increase", "orders-api", "L0.3", "rps")]
    assert {s.subject for s in category_support("traffic_spike_cpu_saturation", same)} == {"orders-api"}


def test_bad_deployment_needs_the_deploy_and_the_errors_on_the_same_service():
    split = [Signal("recent_deploy", "payments-api", "L0.1", "deploy"), Signal("service_errors", "orders-api", "L0.2", "err")]
    assert category_support("bad_deployment", split) == []


# ---------------------------------------------------------------- simulator: scaling direction
async def test_scaling_down_never_clears_saturation():
    repo, env = MemoryRepository(), "traffic_spike_cpu_saturation-00@down"
    await apply(repo, env, "scale_service", {"service": "checkout-api", "replicas": "1"})
    assert not (await health(repo, env, "checkout-api"))["healthy"]
    repo, env = MemoryRepository(), "traffic_spike_cpu_saturation-00@up"
    await apply(repo, env, "scale_service", {"service": "checkout-api", "replicas": "6"})
    assert (await health(repo, env, "checkout-api"))["healthy"]


# ---------------------------------------------------------------- P1: post-remediation telemetry
async def test_cleared_lock_disappears_from_the_tools():
    repo, env = MemoryRepository(), "lock_contention-00@view"
    ctx = ToolContext(env, repo, HashEmbedder())
    blocker = (await get_lock_waits(ctx))["lock_waits"][0]["blocking_pid"]
    await apply(repo, env, "kill_db_session", {"pid": str(blocker)})
    assert (await get_lock_waits(ctx))["lock_waits"] == []
    assert all(q["pid"] != blocker for q in (await get_active_queries(ctx))["sessions"])


async def test_tools_keep_the_remaining_fault_after_a_partial_fix():
    """multi_cause-00 (bad deploy + full disk on orders-api): after the rollback the disk is still full and
    the service's errors stay elevated; only when both faults are cleared does the service look healthy."""
    repo, env = MemoryRepository(), "multi_cause-00@view"
    ctx = ToolContext(env, repo, HashEmbedder())
    err_before = (await get_host_metrics(ctx, "orders-api"))["error_rate_pct"]["last"]

    await apply(repo, env, "rollback_deployment", {"service": "orders-api"})
    host = await get_host_metrics(ctx, "orders-api")
    assert host["disk_pct"]["last"] >= 95                       # the remaining fault is still observable
    assert host["error_rate_pct"]["last"] == err_before         # not every fault on the service is cleared

    await apply(repo, env, "cleanup_disk", {"service": "orders-api"})
    host = await get_host_metrics(ctx, "orders-api")
    assert host["disk_pct"]["last"] < 85 and host["error_rate_pct"]["last"] < err_before


async def test_scaling_changes_replicas_and_spreads_cpu():
    repo, env = MemoryRepository(), "traffic_spike_cpu_saturation-00@scale"
    ctx = ToolContext(env, repo, HashEmbedder())
    before = await get_host_metrics(ctx, "checkout-api")
    await apply(repo, env, "scale_service", {"service": "checkout-api", "replicas": "6"})
    after = await get_host_metrics(ctx, "checkout-api")
    assert after["replicas"] == 6 and after["cpu_pct"]["last"] < before["cpu_pct"]["last"]
    assert after["rps"] == before["rps"]                        # the load itself is real and stays


async def test_renewed_certificate_is_no_longer_expired():
    repo, env = MemoryRepository(), "certificate_expired-00@renew"
    ctx = ToolContext(env, repo, HashEmbedder())
    expired = [c for c in (await check_certificates(ctx))["certificates"] if c["status"] == "EXPIRED"]
    await apply(repo, env, "renew_certificate", {"domain": expired[0]["domain"]})
    now = {c["domain"]: c["status"] for c in (await check_certificates(ctx))["certificates"]}
    assert now[expired[0]["domain"]] == "ok"


def test_the_sign_word_must_qualify_the_number_itself():
    """A distant 'expired' must not license an unsigned number elsewhere in the claim."""
    rec = {"id": "L0.6", "result": {"certificates": [
        {"domain": "api.shop.example", "days_remaining": -0.02, "status": "EXPIRED"},
        {"domain": "payments.shop.example", "days_remaining": 41.5, "status": "ok"}]}}
    assert check_claim({"observation": "api.shop.example expired 0.02 days ago"}, rec) == []
    assert check_claim({"observation": "0.02 days ago api.shop.example expired"}, rec) == []
    far = "api.shop.example still has 0.02 days remaining while payments.shop.example is fine but another one expired"
    assert check_claim({"observation": far}, rec)


# ---------------------------------------------------------------- restart safety
async def test_restart_does_not_resume_old_incidents():
    from datetime import timedelta

    from incident_agent.config import Settings
    from incident_agent.service import IncidentService
    from tests.fakes import oracle_models

    models, _ = oracle_models("disk_full-00")
    svc = IncidentService.in_memory(models, HashEmbedder(), settings=Settings(_env_file=None, recover_max_age_hours=24))
    from incident_agent.simulation.environment import load_scenario
    old = await svc.create_incident(load_scenario("disk_full-00")["alert"], "disk_full-00")
    rec = svc.repo.incidents[str(old["id"])]
    rec["created_at"] = rec["created_at"] - timedelta(hours=48)
    assert await svc.recover() == []
    assert not svc.is_running(str(old["id"]))


async def test_incident_runs_are_bounded_by_the_run_slots():
    import asyncio

    from incident_agent.config import Settings
    from incident_agent.service import IncidentService
    from tests.fakes import oracle_models

    models, _ = oracle_models("disk_full-00")
    svc = IncidentService.in_memory(models, HashEmbedder(), settings=Settings(_env_file=None, max_concurrent_runs=2))
    live, peak = 0, 0

    async def work():
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        await asyncio.sleep(0.02)
        live -= 1

    for i in range(5):
        svc.spawn(f"inc-{i}", work())
    assert all(svc.is_running(f"inc-{i}") for i in range(5))  # queued runs still count as running
    while any(svc.is_running(f"inc-{i}") for i in range(5)):
        await asyncio.sleep(0.01)
    assert peak == 2
