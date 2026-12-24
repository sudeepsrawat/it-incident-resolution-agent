# Runbook: General incident triage

## First five minutes
1. Establish impact: which service, error rate, latency, customers affected.
2. Ask "what changed?": deployments, config changes, traffic, dependencies.
3. Check the four golden signals: latency, traffic, errors, saturation (CPU, memory, disk, DB connections).

## Avoiding red herrings
- A warning that existed before the incident started is probably not the cause.
- Deployments to unrelated services or many hours earlier are rarely the cause.
- The root cause should explain all the symptoms and their timing.

## Safe actions
Low-risk actions (escalation, circuit breakers, log cleanup) can run automatically. Anything that restarts,
rolls back, kills sessions or changes schema requires human approval.
