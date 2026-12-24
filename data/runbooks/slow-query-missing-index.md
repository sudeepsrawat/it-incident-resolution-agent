# Runbook: Slow queries caused by a missing index

## Symptoms
- High PostgreSQL CPU (>90%) and rising average query time.
- Application logs: "slow query detected", 504 Gateway Timeout on read endpoints.
- pg_stat_statements shows a query with high mean time and a "Seq Scan" plan over a large table.

## Diagnosis
1. get_slow_queries: find queries with large mean_ms and plans showing Seq Scan with a Filter on a column.
2. Check recent deployments/migrations: an index dropped or a new query pattern added.
3. Confirm the filter column has no index (plan uses Seq Scan; rows scanned >> rows returned).

## Remediation
- create_index(table, columns) using CREATE INDEX CONCURRENTLY to avoid locking writes. Risk: high (adds IO load during build) - requires approval.
- Temporary mitigation: rate-limit the offending endpoint or roll back the change that introduced the query.

## Escalation
DBA team for very large tables (> 100M rows) where index builds take hours.
