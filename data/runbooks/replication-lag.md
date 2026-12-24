# Runbook: Read replica replication lag

## Symptoms
- Stale reads: data missing right after it was written ("not found immediately after creation").
- replication_lag_s rising from sub-second to minutes.

## Diagnosis
1. get_db_metrics: replication_lag_s trend and replica details (wal receive lag, IO saturation).
2. Confirm the primary is healthy (CPU, connections normal).
3. Common causes: replica disk IO saturation, long-running queries on the replica, network issues.

## Remediation
- route_reads_to_primary(service): temporarily send reads to the primary. Risk: medium - adds load to primary.
- Fix replica IO (larger disk class) or cancel long replica queries; rebuild the replica if lag keeps growing.
