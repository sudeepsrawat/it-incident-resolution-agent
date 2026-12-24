# Runbook: Database connection pool exhaustion

## Symptoms
- Application logs: "Connection is not available, request timed out", "HikariPool ... timed out", "too many clients already", "remaining connection slots are reserved".
- 5xx / 503 responses and very high latency on services that use the database.
- active_connections at or near max_connections on PostgreSQL.

## Diagnosis
1. Check DB metrics: compare active_connections with max_connections; check idle_in_transaction count.
2. List sessions (pg_stat_activity). Many sessions in state "idle in transaction" with long durations point to a transaction leak (missing commit/rollback, exception path not closing the transaction).
3. Correlate with deployments: a recent change to transaction or repository code is a common trigger.
4. Rule out a traffic spike: TPS usually drops, not rises, when the pool is exhausted.

## Remediation
- Immediate relief: terminate_idle_transactions(older_than_seconds=300). Risk: medium; in-flight work in those sessions is rolled back.
- If a deployment introduced the leak: rollback_deployment(service) to the previous version (risk: high, needs approval).
- restart_service(service) releases leaked connections but the leak will return if the code is not fixed.
- Longer term: set idle_in_transaction_session_timeout, use a connection pooler (PgBouncer), and add commit/rollback in finally blocks.

## Escalation
Page the owning service team if sessions return after termination.
