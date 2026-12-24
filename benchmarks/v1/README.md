# v1 baseline (pre-hardening)

Measured 2026-12-24 on commit 9c8760b (+ `--holdout` flag), qwen3:8b via Ollama on an RTX 2060 Super (8 GB),
native PostgreSQL 19, 20 held-out scenarios (variants 01-02 of each category), run sequentially.

**Caveats - these numbers are known to be optimistic** (see the v2 review, findings 2 and 4):
- Scored with the v1 scorer: crashed runs would have been excluded from accuracy (none crashed here),
  culprit matched by substring, remediation "correct" if *any* proposed action matched *any* fix.
- The simulated health check compared executed actions against the scenario's answer key, so
  "task completed" is coupled to the same oracle. Example: `traffic_spike_cpu_saturation-02` was misdiagnosed
  as `slow_query_missing_index` yet scored Fix=Y, Done=Y because one proposed action matched.
- Incident history was live: earlier evaluated incidents were retrievable by `search_past_incidents`.

Kept for comparison only; v2 results use the stricter scorer and a frozen dataset.
