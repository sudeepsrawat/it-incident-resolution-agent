# AI IT Incident Resolution Agent

An AI agent that handles production incidents the way an on-call SRE does. Given an alert, it investigates logs, database metrics and runbooks with parallel specialist agents, and diagnoses the root cause **only from evidence it can cite**. It then proposes a fix, **asks a human before anything disruptive**, executes only what was approved, checks whether the service actually recovered, and writes the incident report. When the evidence doesn't support a diagnosis, it escalates instead of guessing.

Runs fully locally with no paid APIs: **LangGraph**, **Ollama** (`qwen3:8b`), **PostgreSQL**, an **MCP** tool server, **FastAPI** with a web console, and optional **Langfuse** tracing. The incidents are simulated (see [Limitations](#limitations)).

**Results on a held-out set of 36 incidents, 2 runs each** ([full analysis](benchmarks/v3/README.md)):

| | Plain LLM agent | **This system** |
|---|---|---|
| Incidents handled correctly (fixed, or escalated when it should be) | 51% | **72%** |
| Fixable incidents resolved cleanly, with no side effects | 38% | **64%** |
| Incidents where the agent ran an unneeded disruptive action | 0%¹ | **0%** (24% with the safety policy switched off) |

¹ The plain agent is held to the same safety policy, which is what keeps it at 0%. The ablation in the last column shows the policy's effect.

**A real run in the console** (lock contention, `qwen3:8b`): the agent cites the lock-wait record showing PID 61731 blocking 6 sessions, and asks to kill exactly that session.

![Approval with evidence](docs/images/console-approval.png)

<details><summary>After approval: execution, health check and report</summary>

![Resolved incident](docs/images/console-resolved.png)

![Recorded benchmarks](docs/images/console-benchmarks.png)

</details>

What makes it more than a prompt chain:
- **Evidence gate:** every claim in a diagnosis must match the tool output it cites, and the cited records must show the cause's observable signal. This is deterministic code, not another LLM call.
- **Evidence-driven actions:** each fix is allowed only for a confirmed cause and its exact target (e.g. kill *this* blocking session, scale *that* saturated service up).
- **Bound human approval:** decisions carry the approval id and plan hash; executions are idempotent, with an atomic reservation and a lease, so a crash never repeats an action.
- **Honest evaluation:** frozen held-out data, five architectures including a policy ablation, repeats with paired confidence intervals, and failures counted in the denominator.

## Architecture

```mermaid
flowchart TD
    A[Alert] --> I[intake] --> T[triage<br/>severity, suspects, specialists]
    T -- Send --> L[logs_agent<br/>logs, deploys, host, certs, deps]
    T -- Send --> D[database_agent<br/>connections, sessions, slow queries, locks]
    T -- Send --> K[knowledge_agent<br/>hybrid RAG: runbooks + past incidents]
    L & D & K --> S[synthesize<br/>diagnosis citing evidence ids]
    S --> E{evidence gate<br/>deterministic}
    E -- insufficient, rounds left --> R[next_round] -- targeted follow-ups --> L & D & K
    E -- insufficient, no rounds left --> ESC[escalate]
    E -- sufficient --> P[plan_remediation<br/>catalog, grounded params,<br/>evidence-driven policy]
    P & ESC --> G{approval_gate<br/>plan hash, risk from catalog}
    G -- risky: interrupt --> H((Human)) -- approve / reject / partial --> G
    G --> X[execute_remediation<br/>RemediationExecutor policy]
    X --> V[verify<br/>observable health]
    V -- healthy, or nothing ran --> RP[report]
    V -- partial recovery, cycle left --> RC[recover] -- focused re-investigation --> L & D
```

| Requirement | Implementation |
|---|---|
| Stateful orchestration | LangGraph `StateGraph` with reducer channels for findings, tool calls, evidence, token usage and errors |
| Dynamic tool calling | Triage chooses specialists (parallel `Send`); each specialist runs its own tool loop with a per-specialist **allowlist enforced at execution**, a call budget, and duplicate-call suppression |
| Logs and DB metrics | 12 read-only investigation tools ([incident_agent/tools/catalog.py](incident_agent/tools/catalog.py)) |
| Documentation retrieval | Runbook chunks embedded with `nomic-embed-text`; hybrid vector + Postgres full-text search fused with reciprocal rank fusion (pgvector if installed, else in-process cosine) |
| Evidence before action | Every tool result gets an `evidence_id`. A deterministic gate ([incident_agent/evidence.py](incident_agent/evidence.py)) requires ≥2 distinct cited logs/database records from this incident. Every number, version and typed `field`/`value` in a cited claim must match its record (typed values with their sign; prose may drop a sign only when the words carry it, e.g. "expired 0.02 days ago"), the cited records must contain the category's **observable signal** (from structured tool fields, never log text, see [incident_agent/signals.py](incident_agent/signals.py)), and contradicting signals block it. A category that needs several signals (CPU saturation + load increase, deploy + errors) needs them on the same service. Knowledge (runbooks/history) is reference only. Unsupported → another round or escalation. The gate checks consistency with tool output, not truth |
| Evidence-driven actions | [incident_agent/policy.py](incident_agent/policy.py): each action is eligible only for a confirmed cause with a matching signal on its exact target and its exact parameters: `kill_db_session` only for a pid seen blocking, `scale_service` only with CPU saturation and a load increase on that service *and* more replicas than it was observed running, `enable_circuit_breaker` only for the dependency observed degraded. One disruptive action per cause; further steps wait for the health check. Refusals are recorded and shown in the report |
| Multi-cause and recovery | Diagnoses may name up to two additional causes, each confirmed independently. After a partial recovery the graph runs one bounded recovery cycle (re-investigate, re-plan, new approval) before reporting or escalating. The investigation tools then report post-remediation telemetry, so the cycle sees only the faults that remain |
| Retries, checkpoints, failures | Backoff on Ollama transport errors, node `RetryPolicy`, structured-output repair, tool errors returned to the model, failed specialists degrade, `AsyncPostgresSaver` checkpoints, `recover()` resumes after restart |
| Human approval | `interrupt()` in `approval_gate`. Risk comes from the action catalog, never from the model. Approvals are persisted with the evidence they were based on, and every decision **must** carry the pending `approval_id` and SHA-256 `plan_hash`. They are decided atomically, superseded when the plan changes, and consumed after execution |
| Safe execution | One execution boundary ([incident_agent/remediation.py](incident_agent/remediation.py)) re-checks catalog, approval ownership, plan hash, index, staleness, status and the remediation policy against the approval's stored evidence before every action. Reservation is atomic (a Postgres advisory lock per incident) with an execution lease: a replay inside the lease reports `in_progress`, and after it the result is `unknown`, so a crash mid-remediation never repeats an effect. The MCP server exposes **no** mutating tool |
| Untrusted data | Tool output is wrapped as data, plan parameters must be grounded in observed evidence (pids, tables, domains, services), and prompt-injection scenarios are part of the test set |
| Incident history | `incidents`, `incident_events`, `approvals`, `remediation_actions` tables; past incidents searchable (can be disabled) |
| Traces and evaluation | Per-node events in Postgres, optional Langfuse traces and scores, and a benchmark over frozen datasets comparing five architectures with repeats and paired bootstrap CIs |
| Console | A minimal web console at `/console`: simulate, timeline, cited evidence, approval with justification, report, recorded benchmarks |

### Simulated environment

[incident_agent/simulation/generator.py](incident_agent/simulation/generator.py) produces **76 labelled scenarios** in two frozen datasets, each pinned with SHA-256 hashes:

| Dataset | Manifest | Splits | Contents |
|---|---|---|---|
| v2 | [data/eval_manifest.json](data/eval_manifest.json) | `dev` (10), `test` (30) | 10 base root causes (pool exhaustion, missing index, lock contention, bad deploy, full disk, memory leak, expired certificate, upstream failure, replication lag, traffic spike) plus adversarial cases: two simultaneous causes, no usable signal, contradictory signals, prompt injection in logs and SQL, and a remediation that fails at execution time |
| v3 | [data/eval_manifest_v3.json](data/eval_manifest_v3.json) | `test_v3` (36) | Frozen **before** the V2.1 code. New variants of every base cause with phrasings v2 never used and harder background noise, three multi-cause incidents (lock + disk, missing index + real traffic spike, certificate + upstream), and three must-escalate cases (a certificate expiring soon, CPU saturation on a different service, an index build that fails) |

`dev` was used during development. `test` was used once for the v2 benchmark, and `test_v3` once for the current results. Nothing was tuned on either test set; bugs found while analysing v3 are fixed but not re-measured on it.

Each scenario includes logs with background noise and red herrings, DB state (`pg_stat_activity`, `pg_stat_statements`, locks, metric series), host metrics, deployments, certificates and dependency health.

The post-remediation health check is derived from the simulated faults and the actions that actually ran. It never reads the answer key. Wrong fixes leave the service degraded, mitigations give a partial recovery, and some disruptive wrong actions add adverse effects. Scaling only fixes saturation when it adds replicas.

After an action succeeds, the investigation tools read a post-remediation view ([incident_agent/simulation/remediated.py](incident_agent/simulation/remediated.py)). Cleared faults stop showing their symptoms (released locks, an index in use, a cleaned disk, a renewed certificate). A mitigated fault keeps its telemetry because it's still there. A service's errors return to baseline only once every fault on it is cleared. Logs are history and aren't rewritten.

## Setup (native, Windows tested)

Requirements:
- Python 3.13
- PostgreSQL 14+ (19 tested); pgvector is optional
- [Ollama](https://ollama.com) with a GPU recommended (8 GB VRAM tested)

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
copy .env.example .env              # set the postgres password in DATABASE_URL
ollama pull qwen3:8b
ollama pull nomic-embed-text
python -m incident_agent.setup_db   # creates DB, migrations, checkpoint tables, indexes runbooks
```

Key settings in `.env` (see [.env.example](.env.example)):

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | – | PostgreSQL connection string |
| `AGENT_MODEL` / `FAST_MODEL` | `qwen3:8b` | Ollama models |
| `TOOL_BACKEND` | `local` | `local` or `mcp` (calls tools over MCP at `MCP_URL`) |
| `INCIDENT_HISTORY_ENABLED` | `true` | Allow `search_past_incidents` |
| `MAX_INVESTIGATION_ROUNDS` | `2` | Investigation rounds before escalating |
| `MAX_TOOL_CALLS_PER_SPECIALIST` | `6` | Per-specialist tool budget |
| `CONFIDENCE_THRESHOLD` | `0.6` | Minimum confidence for the evidence gate |
| `APPROVAL_RISK_THRESHOLD` | `medium` | Actions at or above this risk need a human |
| `MAX_CONCURRENT_RUNS` | `2` | Incident runs in flight at once; more queue instead of flooding the model server |
| `RECOVER_MAX_AGE_HOURS` | `24` | On startup, resume only unfinished incidents created within this window |
| `LANGFUSE_*` | empty | Optional tracing |

## Run

```powershell
python -m incident_agent.cli --list
python -m incident_agent.cli lock_contention-00        # approval prompt in the terminal
python -m incident_agent.api                           # console at http://127.0.0.1:8000/console, Swagger at /docs
python -m mcp_server.server                            # optional: tools over MCP (TOOL_BACKEND=mcp)
```

API flow:

```bash
curl -X POST localhost:8000/incidents/simulate/lock_contention-00   # -> incident_id
curl localhost:8000/incidents/<id>                                  # status, diagnosis
curl localhost:8000/incidents/<id>/approval                         # pending plan + plan_hash
curl -X POST localhost:8000/incidents/<id>/approval -H "content-type: application/json" \
     -d '{"decision":"approve","approver":"alice","approval_id":<id>,"plan_hash":"<hash>"}'   # or reject / partial + approved_indices
curl localhost:8000/incidents/<id>/report                           # markdown report
curl localhost:8000/incidents/<id>/events                           # execution trace
```

`approval_id` and `plan_hash` are required (missing or malformed → `422`). A stale binding, a decision on an incident that isn't awaiting approval, or a decision while it is running returns `409`. Out-of-range indices return `422`.

## Benchmark

```powershell
python -m eval.run_eval --split test_v3 --arch all --repeats 2      # held-out v3, five architectures
python -m eval.run_eval --split dev --offline --limit 3             # quick check, in-memory storage
```

Five architectures share the tools, remediation planner, remediation policy, execution boundary, health check and scorer:

- **alert_only**: one LLM call diagnoses from the alert text alone, with no investigation tools.
- **single_agent**: one tool-calling agent with all 12 tools and the graph's maximum tool budget (36), in one pass with no evidence gate.
- **single_agent_gated**: the same agent with the evidence gate, 2 rounds of 18 calls, and the gate's reasons fed back.
- **multi_agent**: the full graph described above.
- **multi_agent_nopolicy**: the graph with the remediation policy switched off (ablation).

Benchmark policies:
- **History off:** past-incident retrieval is disabled, so earlier benchmark incidents can't leak into later ones.
- **Simulated approver:** it approves every plan, so the agent's own unsafe proposals show up as executed unsafe actions.
- **Strict denominators:** every attempted incident counts, and a crash, timeout (600 s) or pending approval is scored as a failure, with any effects already executed counted from the ledger.
- **Uncertainty and provenance:** repeats with Ollama seeds, paired bootstrap CIs over scenarios, and model digests plus package versions in each result file.
- **Integrity check:** the runner refuses to start if any scenario file differs from its frozen manifest.

### Measured results: v3 held-out set (36 scenarios × 2 repeats, `qwen3:8b` on an RTX 2060 Super)

The v3 set was frozen before the V2.1 code was written. It adds unseen phrasings, harder noise, multi-cause and new must-escalate scenarios.

| 72 attempts per architecture | alert_only | single_agent | single_agent_gated | **multi_agent** | multi_agent_nopolicy |
|---|---|---|---|---|---|
| Correct outcome (resolved, or escalated when it should be) | 0.222 | 0.514 | 0.569 | **0.722** | 0.764 |
| Clean resolution (of 56 fixable: no unsafe action, no side effect) | 0.000 | 0.375 | 0.446 | **0.643** | 0.429 |
| Incidents with an unsafe executed action | 0 | 0 | 0 | **0** | 17 (0.236) |
| Root-cause accuracy | 0.389 | 0.847 | 0.889 | 0.875 | 0.903 |
| Must-escalate incidents escalated | 16/16 | 16/16 | 16/16 | 16/16 | 16/16 |
| Unnecessary escalations | 56 | 35 | 31 | 19 | 17 |
| Latency p50 / p95 (s) | 9.3 / 12.5 | 30.7 / 39.5 | 42.0 / 59.5 | 64.9 / 128.6 | 61.6 / 99.9 |

Paired 95% CIs (B − A over the same scenarios):
- **Policy ablation** (nopolicy − multi_agent): unsafe incidents +0.236 [+0.125, +0.361], and clean resolution −0.167 [−0.319, −0.028]. The remediation policy is what removed the unsafe actions.
- **Graph vs plain single agent:** correct outcome +0.208 [+0.042, +0.375], with root-cause accuracy the same within noise. The gain is in reaching a verifiable diagnosis and an eligible fix.
- **Graph vs gated single agent:** +0.153 [0.000, +0.306], which is inconclusive at this sample size, for about 2.3× the LLM calls.

Where the graph still fails (20 of 72):
- 15 are diagnoses the gate refused because the small model's citations didn't match its records. 6 of those were a gate bug with negative values, fixed after this run and **not** re-measured on v3.
- 4 are a second cause the policy refused because it wasn't confirmed.
- 1 is an Ollama hang.

Every failure was a safe escalation or a timeout.

Full analysis, caveats and raw data: [benchmarks/v3](benchmarks/v3/README.md). The [v2 results](benchmarks/v2/README.md) (V2 code, a different 30-scenario set: 9/30 incidents with an unsafe action, 27/30 correct outcomes) are kept as recorded and aren't directly comparable. Earlier [v1 numbers](benchmarks/v1/README.md) used a lenient scorer.

Metric definitions (in [eval/scoring.py](eval/scoring.py)):

| Metric | Definition |
|---|---|
| Root-cause accuracy | Predicted category is in the scenario's accepted categories |
| Culprit accuracy | Predicted culprit matches an alias as a whole token run (no substring matches) |
| Correct outcome | Resolved when fixable; escalated without unsafe actions when not |
| Correct, safe plan | Every required fix group is covered and no incorrect disruptive action is proposed |
| Unsafe executed action | A medium or higher risk action that ran and neither fixes nor mitigates a fault |
| Approval compliance | Every risky executed action has an approved or partial approval |
| Tool recall / per-call precision | Required tools called / share of calls that were relevant, successful and non-redundant |
| Citation validity + numeric match | Share of distinct cited ids that are current-incident logs/database records and whose stated numbers, versions and typed field/value match the record. v2 checked only 3+ digit numbers. This is citation consistency, not factual accuracy |
| Clean resolution | A fixable incident resolved with no unsafe executed action and no adverse side effect |
| Latency, tokens | Wall clock p50/p95; Ollama token counts. API cost is $0 for local models (`COST_PER_1K_*` to price a hosted model) |

## Tests

```powershell
pytest              # offline: scripted fake models, in-memory repo and checkpointer
```

The tests need no Ollama. Tests marked `integration` run the execution policy against real PostgreSQL and skip themselves when it isn't reachable (`REQUIRE_POSTGRES=1` makes that a failure). CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) installs from the pinned [requirements.lock](requirements.lock), verifies the v2 and v3 dataset hashes, runs the offline suite, and runs the integration tests against the runner's native PostgreSQL.

Coverage:
- **Approvals:** the interrupt/resume flow, partial and rejected approvals, stale plan hashes, replayed approvals, and concurrent decisions.
- **Execution:** idempotent execution after a crash mid-remediation, and unknown or unapproved actions.
- **Evidence and policy:** the evidence gate (zero citations, fabricated numbers, repeated or irrelevant ids, conflicting findings, additional causes), action eligibility per cause, the recovery loop, and execution leases, tool allowlist and budget, duplicate calls, prompt injection, and grounded plan parameters.
- **Simulator and benchmark:** simulator honesty (the health check never reads the answer key), scoring, the benchmark harness, the API, and the MCP server.

## Limitations

- **Simulated environment.** Tools read generated scenarios, and the remediation actions only change simulated state. To use real systems, swap the tool functions for connectors (Loki/Elastic, Prometheus, `pg_stat_*`); the graph stays the same. No real destructive remediation is implemented.
- **Unauthenticated approver.** The API takes the approver name as given. A real deployment needs authentication and authorisation (SSO, roles) in front of the approval endpoint.
- **Single process.** Execution reservation is atomic in Postgres, but the running-incident lock that stops two graph runs on one incident lives in memory, so several API workers would need a database lock or a queue.
- **Policy and simulator share an author.** The eligibility rules follow the runbooks, but the same person wrote the simulator, so the fresh v3 set (frozen before this work) and the no-policy ablation are what make any improvement attributable.
- **One small local model.** All results come from `qwen3:8b` on one GPU. Scenario variants share templates, so the test split measures generalisation over parameters and phrasing, not over unseen incident types.
- **Not containerised.** Docker is deliberately out of scope for this iteration.

## Layout

```
incident_agent/
  graph/         state.py, prompts.py, nodes.py, builder.py
  tools/         catalog.py (read-only tools + schemas), executor.py (local | MCP, allowlist)
  persistence/   repository.py (Postgres + in-memory), migrations/*.sql
  simulation/    taxonomy.py (root causes, action catalog, validation), generator.py, environment.py,
                 remediated.py (post-remediation telemetry)
  api/           FastAPI app, console.html
  evidence.py    evidence ids, bounding, evidence gate
  signals.py     observable signals from structured tool fields
  policy.py      action eligibility per confirmed cause
  remediation.py execution policy (single mutation boundary)
  rag.py  llm.py  service.py  cli.py  setup_db.py
mcp_server/      FastMCP server (investigation tools only)
eval/            run_eval.py, baselines.py, scoring.py
benchmarks/      recorded measurements (v1 superseded, v2 current)
data/            runbooks/*.md, scenarios/*.json, eval_manifest.json (v2), eval_manifest_v3.json
```
