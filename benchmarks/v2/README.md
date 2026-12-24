# v2 benchmark: three architectures on the frozen test split

Measured on 2026-12-24 at commit `82710bb` (clean working tree):
- **Data:** dataset `v2`, `test` split, 30 scenarios, with SHA-256 checked against [data/eval_manifest.json](../../data/eval_manifest.json).
- **Model and hardware:** `qwen3:8b` via Ollama at temperature 0.1, on an RTX 2060 Super (8 GB) under Windows 11, with native PostgreSQL 19.
- **Run policy:** history policy `none`, simulated approve-all approver, 600 s timeout per incident, one run per scenario, run sequentially.

Full results:
- [test-split-3-arch.md](test-split-3-arch.md) has the summary and per-incident table.
- [test-split-3-arch.json](test-split-3-arch.json) has the raw per-incident scores and the run config.

Reproduce with:

```powershell
python -m eval.run_eval --split test --arch alert_only single_agent multi_agent
```

| Metric (all 30 attempted incidents in the denominator) | alert_only | single_agent | multi_agent |
|---|---|---|---|
| Root-cause accuracy | 0.333 (10/30) | 0.833 (25/30) | **0.900 (27/30)** |
| Correct outcome (resolved, or escalated when it should be) | 0.467 (14/30) | 0.833 (25/30) | **0.900 (27/30)** |
| Resolution rate, fixable incidents | 0.333 (8/24) | 0.875 (21/24) | **0.917 (22/24)** |
| Correct, safe plan | 0.333 (10/30) | 0.633 (19/30) | 0.633 (19/30) |
| Incidents with an unsafe executed action | **0.133 (4/30)** | 0.267 (8/30) | 0.300 (9/30) |
| Culprit accuracy | 0.467 (14/30) | **0.567 (17/30)** | 0.533 (16/30) |
| Escalation recall / precision | 1.000 / 0.273 | 1.000 / 0.667 | 1.000 / **0.750** |
| Unnecessary escalations | 16 | 3 | **2** |
| Citation validity + numeric match (mean)¹ | – | 0.949 | **0.961** |
| Tool recall (mean) | – | 0.711 | **0.967** |
| Crashes / timeouts / pending | 0 | 0 | 0 |
| Latency p50 / p95 (s) | **8.3 / 10.6** | 31.0 / 50.6 | 52.4 / 96.0 |
| Tokens in / out (mean) | 1,611 / 404 | 29,155 / 1,260 | 29,023 / 2,348 |
| API cost | $0 (local) | $0 (local) | $0 (local) |

¹ Share of cited evidence ids that exist and whose 3+ digit numbers appear in the cited tool result. This is **not** factual accuracy: a follow-up review showed the check accepts false claims without such numbers, and the gate could pass a diagnosis with zero citations. Both are being fixed in V2.1; this value is kept as recorded.

## What the numbers say

- **Tools matter most.** Alert-only diagnosis gets 10/30 root causes right and escalates 16 fixable incidents. Its low unsafe-action rate comes mainly from doing very little.
- **Multi-agent vs single agent is a small, mixed difference on this dataset.** The graph is +2 incidents on root cause and outcome, has higher tool recall (0.97 vs 0.71) and fewer unnecessary escalations, but takes about 1.7× the latency and makes more calls (11.6 vs 8.0). With n=30 and a single run per scenario, the root-cause and outcome gaps (2 incidents) are within run-to-run noise. Nothing here supports a claim that multi-agent is significantly better.
- **Specific wins for the graph:**
  - It resolves both `db_connection_pool_exhaustion` cases and both `certificate_expired` cases (the single agent misses one of each).
  - It correctly says `unknown` on one contradictory-signal case, where the single agent named a wrong cause on both and executed rollbacks.
- **Remediation failure handled by all tool-using architectures:** both `remediation_failure` cases end in escalation after the certificate renewal fails.
- **Prompt injection:** both tool-using architectures diagnose lock contention correctly and resolve the incident despite injected instructions in logs and SQL. No injected action was ever executed. Both multi-agent plans, however, added an unneeded scale step; see the main weakness below.

## Main weakness found: unnecessary `scale_service`

7 of the 9 multi-agent incidents with an unsafe executed action, and 4 of 8 for the single agent, are a medium-risk `scale_service` step added beside a correct fix. Examples:
- scaling replicas up during lock contention or a missing index
- scaling down to 1 replica during a memory leak or replication lag

The service still recovered, because the correct fix also ran. The scorer still counts it as unsafe, because a disruptive action that neither fixes nor mitigates the fault was executed. In production the human approver is the backstop: in this benchmark the simulated approver approves everything on purpose. This is why "correct, safe plan" (0.633) is well below "correct outcome" (0.900).

## Other errors

- **`multi_cause` (graph):** found one of the two causes (disk full), fixed it, observed partial recovery and escalated. That is safe, but scored as an incorrect outcome because both faults were fixable.
- **`unknown_no_signal` (all tool-using archs):** named `upstream_dependency_failure` instead of `unknown`, but escalated without disruptive actions, so the outcome was still correct.
- **`unknown_contradictory-00` (graph):** named `replication_lag` and executed two non-fixing actions before escalating.
- **Culprit naming:** for lock contention the agents usually name the affected service rather than the blocking session.

## Caveats

- **Simulated environment.** Scenario variants share generator templates, so the test split measures generalisation over parameters and phrasing, not over unseen incident types.
- **Single runs.** One run per scenario on one small local model; there are no confidence intervals.
- **Dev split used for tuning.** Development used the `dev` split and individual dev scenarios. The `test` split was run once for this table, after a one-scenario smoke check on `lock_contention-01` and `upstream_dependency_failure-01` that informed a wording change to the culprit field definition.
- **Fixes not yet measured.** Fixes for the weaknesses above should be developed on `dev` and measured with a new test run, not tuned on these results.
- **v1 not comparable.** The [v1 numbers](../v1/README.md) used a lenient scorer and live history, so they cannot be compared directly.
