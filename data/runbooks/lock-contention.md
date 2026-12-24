# Runbook: Lock contention / blocking transactions

## Symptoms
- Errors: "canceling statement due to lock timeout", "deadlock detected", requests hanging on writes.
- lock_wait_count rising; sessions waiting on wait_event "Lock:transactionid" or "Lock:relation".

## Diagnosis
1. get_lock_waits: identify blocking_pid values and how many sessions each blocks.
2. get_active_queries: inspect the blocking session - user, application, state, duration. A manual session (psql, BI tool) left "idle in transaction" is a frequent culprit.
3. Confirm the blocked queries all touch the same relation as the blocker.

## Remediation
- kill_db_session(pid=<blocking pid>) with pg_terminate_backend. Risk: high - the blocker's transaction is rolled back; requires approval.
- Alternatively terminate_idle_transactions(older_than_seconds=600) if the blocker is idle in transaction.
- Prevent recurrence: lock_timeout and idle_in_transaction_session_timeout for human users; read-only replicas for analysts.

## Escalation
If the blocker is a migration or batch job, coordinate with its owner before killing it.
