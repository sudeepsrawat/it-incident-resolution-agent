# AI IT Incident Resolution Agent

An agent that investigates production incidents the way an SRE would. It reads logs, database metrics and runbooks, works out the root cause, proposes a fix, asks a human before doing anything disruptive, checks that the fix worked and writes the incident report.

Everything runs locally: **LangGraph** and **local Ollama models** (`qwen3:8b`, `nomic-embed-text`), with **PostgreSQL** for incident history and checkpoints, an **MCP** tool server, **FastAPI**, **Langfuse** tracing and **Docker**.

## Architecture

```mermaid
flowchart TD
    A[Incident / Alert] --> I[intake]
    I --> T[triage<br/>structured output: severity, suspects, which specialists]
    T -- Send fan-out --> L[logs_agent<br/>logs, deploys, host metrics, certs, deps]
    T -- Send --> D[database_agent<br/>connections, sessions, slow queries, locks]
    T -- Send --> K[knowledge_agent<br/>hybrid RAG over runbooks + past incidents]
    L --> S[synthesize<br/>root cause + confidence]
    D --> S
    K --> S
    S -- low confidence & follow-ups --> R[next_round] -- Send targeted follow-ups --> L & D & K
    S --> P[plan_remediation<br/>actions validated against catalog]
    P --> G{approval_gate<br/>risk from catalog}
    G -- medium/high risk: interrupt --> H((Human))
    H -- approve / reject / partial --> G
    G --> X[execute_remediation]
    X --> V[verify<br/>health check]
    V --> RP[report<br/>persist incident + metrics]
```

| Requirement | How it is met |
|---|---|
| Stateful orchestration | LangGraph `StateGraph`; findings, tool calls and token usage are kept in reducer channels |
| Dynamic tool selection | Triage chooses which specialists run (sent in parallel with `Send`); each specialist runs its own tool-calling loop over its toolset |
| Logs and DB metrics | 12 investigation tools ([incident_agent/tools/catalog.py](incident_agent/tools/catalog.py)) |
| Documentation retrieval | Runbook chunks embedded with `nomic-embed-text` and searched with hybrid vector + Postgres full-text search, combined by reciprocal rank fusion; pgvector is used when installed |
| Retries / checkpoints / failures | Backoff on Ollama transport errors, node `RetryPolicy`, a repair step for structured output, tool errors returned to the model so it can correct itself, failed specialists degrade instead of crashing, `AsyncPostgresSaver` checkpoints, and `recover()` resumes interrupted incidents on startup |
| Human approval | `interrupt()` in `approval_gate`. Risk comes from the action catalog, never from the model; low-risk actions run automatically |
| Incident history | `incidents`, `incident_events` (trace), `approvals` and `remediation_actions` tables; past incidents are searchable by the knowledge agent |
| Traces and evaluation | Per-node events in Postgres, optional Langfuse callbacks and scores, and an evaluation harness over 30 labelled scenarios |

### Simulated environment

[incident_agent/simulation/generator.py](incident_agent/simulation/generator.py) produces **30 labelled scenarios** across 10 root-cause types:
- pool exhaustion
- missing index
- lock contention
- bad deploy
- disk full
- memory leak
- expired certificate
- upstream failure
- replication lag
- traffic spike

Each scenario contains:
- realistic logs with background noise, unrelated warnings and a red-herring deployment
- DB state: `pg_stat_activity`, `pg_stat_statements`, locks and metric series
- host metrics, deployments, certificates and dependency health
- a `ground_truth` block used only by the evaluator and the simulated health check

To use real systems instead, replace the scenario-backed tool functions with connectors (Loki/Elastic, Prometheus, `pg_stat_*`); the graph doesn't change.

## Setup (Windows, native PostgreSQL + Ollama)

```powershell
.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
copy .env.example .env        # then set the postgres password in DATABASE_URL
ollama pull qwen3:8b
ollama pull nomic-embed-text
python -m incident_agent.setup_db   # creates DB, tables, checkpoint tables, indexes runbooks
```

## Run

```powershell
# Interactive, one scenario, with an approval prompt in the terminal
python -m incident_agent.cli --list
python -m incident_agent.cli lock_contention-00

# API (Swagger UI at http://127.0.0.1:8000/docs)
python -m incident_agent.api

# Optional: serve tools over MCP and have the agent use them (TOOL_BACKEND=mcp in .env)
python -m mcp_server.server
```

API flow:

```bash
curl -X POST localhost:8000/incidents/simulate/lock_contention-00            # -> incident_id
curl localhost:8000/incidents/<id>                                           # status, diagnosis
curl localhost:8000/incidents/<id>/approval                                  # pending plan
curl -X POST localhost:8000/incidents/<id>/approval -H "content-type: application/json" \
     -d '{"decision":"approve","approver":"alice"}'                          # or reject / partial
curl localhost:8000/incidents/<id>/report                                    # markdown report
curl localhost:8000/incidents/<id>/events                                    # execution trace
```

## Evaluation

```powershell
python -m eval.run_eval                     # all 30 scenarios (Postgres)
python -m eval.run_eval --variants 1        # one scenario per category
python -m eval.run_eval --offline --category disk_full
```

Metrics, saved to `eval/results/*.md|json` and the `eval_runs` table:

| Metric | Definition |
|---|---|
| Root-cause accuracy | Predicted category matches the ground truth |
| Culprit accuracy | Predicted culprit matches the ground truth (or one of its aliases) |
| Tool recall | Share of the required tools the agent called |
| Tool precision | Share of the tools it called that were relevant |
| Remediation accuracy | A proposed action, with its parameters, matches a known fix |
| Task completion | A report was written and the service passed the health check after remediation |
| Latency | p50/p95 wall clock per incident |
| Tokens / cost | Total tokens and an estimated cost (`COST_PER_1K_*`; $0 for local models, set them to compare with a hosted price) |

The evaluator plays the human approver and approves every plan, so the metrics measure the agent's own judgment.

## Docker

```bash
docker compose up -d db
docker compose --profile setup run --rm setup
docker compose up -d mcp api
```

The Docker Postgres is mapped to host port **5433** so it doesn't clash with a native install. Ollama runs on the host so it can use the GPU. For Langfuse, run the [official self-hosted compose](https://langfuse.com/self-hosting/docker-compose) and set `LANGFUSE_*`.

## Tests

```powershell
pytest
```

The tests use scripted fake models plus an in-memory repository and checkpointer, so they need neither Ollama nor Postgres. They cover:
- approval interrupt and resume
- rejection
- auto-approval of low-risk actions
- the low-confidence second round
- recovery from tool errors
- the API flow
- plan validation
- scoring

## Layout

```
incident_agent/
  graph/         state.py, prompts.py, nodes.py, builder.py
  tools/         catalog.py (tools + schemas), executor.py (local | MCP transport)
  persistence/   repository.py (Postgres + in-memory), migrations/*.sql
  simulation/    taxonomy.py (root causes, action catalog + risk), generator.py, environment.py
  api/           FastAPI app
  rag.py  llm.py  service.py  cli.py  setup_db.py
mcp_server/      FastMCP server exposing the same tools
eval/            run_eval.py, scoring.py
data/            runbooks/*.md, scenarios/*.json
```
