# Runbook: Memory leak and OOMKilled restarts

## Symptoms
- Pods/containers restarting repeatedly; "OOMKilled" in logs.
- mem_pct grows steadily, drops after each restart, then grows again (saw-tooth).
- GC overhead warnings.

## Diagnosis
1. get_host_metrics(service): memory trend and restart count.
2. get_recent_deployments: a change adding caching or buffering without limits is a common trigger.
3. Check logs for cache sizes or unbounded collections.

## Remediation
- restart_service(service) buys time but the leak returns. Risk: medium.
- rollback_deployment(service) if a recent deployment introduced the leak. Risk: high - requires approval.
- Longer term: bounded caches (LRU with max size), memory limits with headroom, heap profiling.
