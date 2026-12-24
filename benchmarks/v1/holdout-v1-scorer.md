# Evaluation report

- Run: `2c4981cf-61e5-498f-b099-ae5966815bee`  
- Model: `qwen3:8b`  
- Scenarios: 20

| Metric | Value |
|---|---|
| root_cause_accuracy | 0.95 |
| culprit_accuracy | 0.7 |
| tool_recall | 0.9 |
| tool_precision | 0.796 |
| remediation_accuracy | 1.0 |
| task_completion_rate | 1.0 |
| latency_p50_s | 63.71 |
| latency_p95_s | 73.66 |
| avg_llm_calls | 17.35 |
| avg_input_tokens | 24924.65 |
| avg_output_tokens | 1891.7 |
| avg_cost_usd | 0.0 |
| crashed | 0 |

## Per category

| Category | n | Root cause correct | Completed |
|---|---|---|---|
| bad_deployment | 2 | 2 | 2 |
| certificate_expired | 2 | 2 | 2 |
| db_connection_pool_exhaustion | 2 | 2 | 2 |
| disk_full | 2 | 2 | 2 |
| lock_contention | 2 | 2 | 2 |
| memory_leak | 2 | 2 | 2 |
| replication_lag | 2 | 2 | 2 |
| slow_query_missing_index | 2 | 2 | 2 |
| traffic_spike_cpu_saturation | 2 | 1 | 2 |
| upstream_dependency_failure | 2 | 2 | 2 |

## Incidents

| Scenario | Predicted | RC | Tool recall | Fix | Done | Latency s |
|---|---|---|---|---|---|---|
| bad_deployment-01 | bad_deployment | Y | 0.67 | Y | Y | 64.4 |
| bad_deployment-02 | bad_deployment | Y | 1.00 | Y | Y | 63.21 |
| certificate_expired-01 | certificate_expired | Y | 1.00 | Y | Y | 48.97 |
| certificate_expired-02 | certificate_expired | Y | 0.67 | Y | Y | 36.77 |
| db_connection_pool_exhaustion-01 | db_connection_pool_exhaustion | Y | 1.00 | Y | Y | 70.95 |
| db_connection_pool_exhaustion-02 | db_connection_pool_exhaustion | Y | 1.00 | Y | Y | 64.72 |
| disk_full-01 | disk_full | Y | 1.00 | Y | Y | 45.88 |
| disk_full-02 | disk_full | Y | 0.67 | Y | Y | 36.82 |
| lock_contention-01 | lock_contention | Y | 1.00 | Y | Y | 74.23 |
| lock_contention-02 | lock_contention | Y | 1.00 | Y | Y | 73.66 |
| memory_leak-01 | memory_leak | Y | 1.00 | Y | Y | 42.13 |
| memory_leak-02 | memory_leak | Y | 0.67 | Y | Y | 63.83 |
| replication_lag-01 | replication_lag | Y | 1.00 | Y | Y | 63.71 |
| replication_lag-02 | replication_lag | Y | 1.00 | Y | Y | 68.34 |
| slow_query_missing_index-01 | slow_query_missing_index | Y | 1.00 | Y | Y | 70.72 |
| slow_query_missing_index-02 | slow_query_missing_index | Y | 1.00 | Y | Y | 65.72 |
| traffic_spike_cpu_saturation-01 | traffic_spike_cpu_saturation | Y | 1.00 | Y | Y | 55.31 |
| traffic_spike_cpu_saturation-02 | slow_query_missing_index | N | 1.00 | Y | Y | 50.51 |
| upstream_dependency_failure-01 | upstream_dependency_failure | Y | 0.67 | Y | Y | 48.73 |
| upstream_dependency_failure-02 | upstream_dependency_failure | Y | 0.67 | Y | Y | 56.57 |