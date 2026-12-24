# Runbook: Third-party / upstream dependency failure

## Symptoms
- Timeouts (ReadTimeout, "timed out calling <vendor>") and retries exhausted to one external dependency.
- Our own hosts, database and recent deployments look healthy.
- Latency on the calling service rises to the client timeout (e.g. 30s).

## Diagnosis
1. get_dependency_status: confirm the vendor's latency/error rate is degraded while others are healthy.
2. get_db_metrics and get_host_metrics: rule out internal causes.
3. Check the vendor's status page.

## Remediation
- enable_circuit_breaker(service, dependency): fail fast and serve fallbacks. Risk: low.
- escalate(team="vendor-management", reason=...): open a ticket with the vendor.
- Do NOT restart or roll back our services; it will not help.
