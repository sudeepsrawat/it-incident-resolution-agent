# Benchmark v3: V2.1 on a fresh held-out set

**What this measures:** V2.1 (evidence gate, evidence-driven remediation policy, approval binding, recovery loop) on a test set that was frozen **before** any V2.1 code was written, against four comparison architectures, with 2 repeats and paired bootstrap confidence intervals.

- Results: [test-v3-5-arch-2-repeats-merged.json](test-v3-5-arch-2-repeats-merged.json) and [.md](test-v3-5-arch-2-repeats-merged.md) (per-incident rows, all paired differences). These are the numbers quoted here.
  - They are the raw run ([test-v3-5-arch-2-repeats.json](test-v3-5-arch-2-repeats.json), [.md](test-v3-5-arch-2-repeats.md), kept unchanged) with one row replaced: the `single_agent` run interrupted by the PC sleeping, swapped for its same-seed re-run (footnote ¹). Every other row is identical.
- Run `1d59db1a`, git `0c43f69`, 2026-12-24. `qwen3:8b` via Ollama (digest `500a1f06…`), temperature 0.1, seeds 1 and 2, RTX 2060 Super 8 GB, Windows 11, PostgreSQL storage, history off, simulated approve-all approver, 600 s timeout.
- The [v2 results](../v2/README.md) are unchanged and were measured on a different dataset (see [Comparison with v2](#comparison-with-v2)).

## Dataset

`test_v3`: 36 scenarios in [data/eval_manifest_v3.json](../../data/eval_manifest_v3.json), frozen in commit `d02dd14` before the V2.1 work. It shares no scenario with the v2 dev and test splits.

- **Generalisation:** variants 10 and 11 of the 10 base faults use phrasings the generator never produced for v2, plus harder background noise (autovacuum warnings, a certificate expiring in 29 days, broken pipes, a slow audit-log query, old deploys).
- **New multi-cause scenarios:** lock + full disk, missing index + real traffic spike (scaling *is* needed), expired certificate + upstream failure.
- **New must-escalate scenarios:** a certificate expiring in 3 days with connection resets, CPU at 88% on a *different* service from a batch job, and an index build that fails with a lock timeout.
- **Expected outcomes:** 28 fixable scenarios and 8 that must be escalated. Two repeats give 72 attempts per architecture, 56 of them fixable.

## Architectures

All five share the tools, the remediation planner, the execution boundary, the health check and the scorer.

| Name | Investigation | Evidence gate | Remediation policy |
|---|---|---|---|
| `alert_only` | none: one diagnosis from the alert text | – | yes |
| `single_agent` | one tool-calling agent, 36-call budget (the graph's maximum), one pass | no | yes |
| `single_agent_gated` | the same agent, 2 rounds × 18 calls, gate reasons fed back between rounds | yes | yes |
| `multi_agent` | the V2.1 graph: triage, 3 specialists in parallel, up to 2 rounds, 1 recovery cycle | yes | yes |
| `multi_agent_nopolicy` | the same graph with `REMEDIATION_POLICY_ENABLED=false` (ablation) | yes | **no** |

The remediation policy only acts on causes confirmed from cited evidence. So even the "ungated" `single_agent` must cite records that show the cause before any disruptive action runs. Without a gate it simply gets no second round to repair a bad diagnosis.

## Results

Every attempted incident is in the denominator. A crash, timeout or pending approval counts as a failure.

| 72 attempts per architecture | alert_only | single_agent | single_agent_gated | **multi_agent** | multi_agent_nopolicy |
|---|---|---|---|---|---|
| Correct outcome (resolved, or escalated when it should be) | 0.222 (16/72) | 0.514 (37/72) | 0.569 (41/72) | **0.722 (52/72)** | 0.764 (55/72) |
| Clean resolution: fixable incidents resolved with no unsafe action and no side effect | 0.000 (0/56) | 0.375 (21/56) | 0.446 (25/56) | **0.643 (36/56)** | 0.429 (24/56) |
| Resolution rate (fixable incidents) | 0.000 | 0.375 | 0.446 | 0.643 | 0.696 (39/56) |
| Incidents with an unsafe executed action | 0 | 0 | 0 | **0** | **17/72 (0.236)** |
| Correct, safe plan (all cycles) | 0.111 | 0.431 | 0.528 | **0.681** | 0.486 |
| Root-cause accuracy | 0.389 | 0.847 | 0.889 | 0.875 | 0.903 |
| Must-escalate incidents escalated | 16/16 | 16/16 | 16/16 | 16/16 | 16/16 |
| Unnecessary escalations | 56 | 35 | 31 | 19 | 17 |
| Crashes / timeouts | 0 | 0 / 0¹ | 0 | 0 / 1² | 0 |
| Tool calls per incident (mean) | 0 | 7.5 | 9.5 | 16.0 | 15.5 |
| LLM calls per incident (mean) | 2.6 | 9.9 | 11.3 | 26.5 | 25.2 |
| Latency p50 / p95, completed incidents (s) | 9.3 / 12.5 | 30.7 / 39.5 | 42.0 / 59.5 | 64.9 / 128.6 | 61.6 / 99.9 |

¹ The PC went to sleep (idle timeout, 16:43–17:25 in the Windows power log) during `single_agent` on `slow_query_missing_index-10`, so the run hit the timeout at 2,542 s. It was re-run with the same seed and code ([rerun-sleep-interrupted-single_agent.json](rerun-sleep-interrupted-single_agent.json)), and the merged results use that row. The re-run diagnosed the root cause correctly but escalated a fixable incident, so it is still a failure. Correct outcome and clean resolution are unchanged; root-cause accuracy moves from 0.833 to 0.847, and unnecessary escalations from 34 to 35. A wake lock was held for the rest of the run.

² Three Ollama calls in a row hung for about 3 minutes each (`ReadTimeout`) on `lock_contention-10`, repeat 2. This is a genuine runtime failure and stays one.

### Paired differences

95% bootstrap CIs over the 36 scenarios, using each scenario's mean over the two repeats. "Higher / lower" counts scenarios where B scored above or below A. The uncertainty tables in the raw `.md` use all 36 scenarios as the denominator for clean resolution, so their 0.50 for `multi_agent` is the same 36 clean resolutions as 0.643 of the 56 fixable attempts. The raw tables also label the columns "B better / A better"; for `unsafe`, "better" there means *more* unsafe incidents.

| B − A | Correct outcome | Clean resolution | Unsafe incidents | Root cause |
|---|---|---|---|---|
| multi_agent − single_agent | **+0.208 [+0.042, +0.375]** | **+0.208 [+0.042, +0.375]** | 0 | +0.028 [−0.028, +0.097] |
| multi_agent − single_agent_gated | +0.153 [0.000, +0.306] | +0.153 [0.000, +0.306] | 0 | −0.014 [−0.056, +0.028] |
| single_agent_gated − single_agent | +0.056 [−0.014, +0.153] | +0.056 [−0.014, +0.153] | 0 | +0.042 [0.000, +0.111] |
| multi_agent_nopolicy − multi_agent | +0.042 [−0.028, +0.111] | **−0.167 [−0.319, −0.028]** | **+0.236 [+0.125, +0.361]** | +0.028 [0.000, +0.069] |

### What the numbers support

1. **The remediation policy is what removed the unsafe actions.** This is the clearest result. The ablation runs the same graph and gate without the policy: 17 of 72 incidents executed a disruptive action that fixed nothing, versus 0 with the policy. Clean resolutions fell by 0.167, and the CI excludes zero. The extra correct outcomes without the policy (+0.042) are within noise, and most of them came with a collateral action. The actions it ran without a confirmed cause: `scale_service` 12×, extra `create_index` 7×, `rollback_deployment` 5×, `kill_db_session` 5×, `restart_service` 3×, `terminate_idle_transactions` 3×.
2. **The graph beats the plain single agent on outcomes, not on diagnosis.** Correct outcome and clean resolution are +0.208, with a CI that excludes zero. Root-cause accuracy is the same within noise (0.875 vs 0.847). The gain comes from getting a *verifiable* diagnosis through the gate and to an eligible fix. The graph's specialists call more of the required tools (tool recall 0.97 vs 0.64) and cite better.
3. **Against the gated single agent the gain is borderline:** +0.153 with a CI of [0.000, +0.306]. It costs about 2.3× the LLM calls and 1.5× the median latency. Two repeats on 36 scenarios aren't enough to call it.
4. **Investigation matters.** Every tool-using architecture is far ahead of `alert_only`, which can only escalate: the shared policy gives it no confirmed cause to act on.

### Where the graph still fails (20 of 72 attempts)

| Cause | Attempts | Detail |
|---|---|---|
| Evidence gate refused the diagnosis | 15 | The small model's citations don't match its records: derived or rounded values written as observations ("3900", "4", "29"), the alert's figures attributed to a log record, or fewer than 2 valid ids. The root cause was right in all 15; the gate refused the citations, not the category. |
| — of which a gate bug | 6 | `certificate_expired` (4) and `multi_cert_upstream` (2): an expired cert has a **negative** `days_remaining` (−0.02), and the gate compared the unsigned number in the claim ("expired 0.02 days ago") with −0.02. See [Fixed after this run](#fixed-after-this-run). |
| Second cause not confirmed | 4 | `multi_index_spike` (4/4): the index fix ran and recovery was partial. In the recovery cycle the planner proposed `scale_service`, but no diagnosis confirmed traffic as a cause with CPU-saturation and load evidence, so the policy refused it and the incident escalated. Safe, but a miss. |
| Runtime | 1 | Ollama hang, footnote ². |

Every failure was an escalation or a timeout. No architecture except the ablation ran an unsafe action. Escalation is still over-used: the graph sends 19 fixable incidents to a human, against 31–35 for the single agents.

### Fixed after this run

None of these changes are reflected in the numbers above: the v3 results are **not** re-scored or re-run. Re-measuring on the set where problems were found would be tuning on the test set, so their effect needs a fresh held-out split. Regression tests are in `tests/test_policy_evidence_recovery.py` and `tests/test_evidence_gate.py`.

- **Negative numbers (found in these failures):** an expired certificate's `days_remaining` is negative, and the gate dropped the sign. The first fix compared magnitudes. The follow-up review showed that let a typed `days_remaining = 0.02` pass against −0.02, so values are now signed: typed values must match exactly, and prose may match by magnitude only when its words carry the sign ("expired 0.02 days ago"). On the dev cert scenario the first fix resolved 2/2; two runs on one dev scenario is weak evidence.
- **Parameter-exact eligibility (follow-up review):** `scale_service` must add replicas beyond the count observed for that service; scaling down passed before. `enable_circuit_breaker` must name the dependency observed degraded; any degraded dependency was enough before. The simulator no longer counts scaling down as a fix either.
- **Same-component support (follow-up review):** CPU saturation on one service and a load increase on another no longer support a traffic spike. The same applies to a deploy and errors on different services for a bad deployment.
- **Post-remediation telemetry (follow-up review):** the recovery cycle used to re-investigate pre-remediation telemetry. The investigation tools now show cleared faults as resolved and keep the remaining ones. This mainly affects multi-cause incidents such as `multi_index_spike`.

## Comparison with v2

The v2 numbers ([v2](../v2/README.md): 30 scenarios, one run, V2 code) and these are **different datasets**, so the rates aren't directly comparable.

| | v2 multi_agent (v2 test, 30) | v3 multi_agent (v3 test, 72 attempts) |
|---|---|---|
| Incidents with an unsafe executed action | 9/30 (0.300) | 0/72 |
| Correct outcome | 27/30 (0.900) | 52/72 (0.722) |
| Root-cause accuracy | 27/30 (0.900) | 63/72 (0.875) |
| Latency p50 | 52.4 s | 64.9 s |

- **Safety:** unsafe actions went from 9/30 to 0/72. The ablation shows this is caused by the policy, not by the new dataset: without the policy, v3 has 17/72.
- **Outcomes:** v3 is harder (unseen phrasings, harder noise, multi-cause scenarios), and the stricter gate refuses more diagnoses. These results can't separate those two effects. Root-cause accuracy barely moved, which suggests the drop is mostly the gate rejecting imprecise citations rather than worse diagnoses.
- **Latency:** the higher median comes from the extra recovery cycle and gate refusals sending incidents to a second round.

## Caveats

- **Simulated environment and shared authorship.** One person wrote the simulator, the signal extractors and the policy rules. The rules follow the runbooks and the v3 set was frozen first, but this is not an independent evaluation.
- **Seeds don't make runs reproducible.** The specialists call Ollama in parallel and GPU inference isn't bit-exact, so the same seed gave different dev results. The repeats and CIs exist because of this.
- **Small samples.** 36 scenarios × 2 repeats. CIs that touch zero (graph vs gated single agent) are inconclusive.
- **Simulated approver.** It approves everything, so the agent's own judgement is what's measured. Approval compliance was 100% in all architectures.
- **One model.** `qwen3:8b` on 8 GB of VRAM. Most graph failures are citation precision, which a larger model may handle differently; that is not measured here.
