# Benefits Support Triage

An AI triage system for Oracle HCM Cloud Benefits support posts. It classifies
each post into a fixed Benefits taxonomy, retrieves the policy language and
previously resolved tickets that bear on it, and either surfaces an existing
answer or drafts a grounded, cited reply for a human reviewer. When the
evidence is weak or the question needs account data it can't see, it
escalates instead of guessing.

It is reachable through a three-pane reviewer UI backed by an Express API, and
through an [MCP](https://modelcontextprotocol.io) server that exposes retrieval
and triage to any MCP host (Claude Desktop, Claude Code, Cursor). Underneath
both runs the v2 agent: a bounded tool-use loop with token budgeting, a per-run
tool registry and OpenTelemetry tracing, serving `POST /api/triage`.

On `claude-sonnet-4-6` it scores 39/40 of the 40 golden cases in CI (nightly
gate: 0.975, floor 0.95), with every retrieval, loop and escalation metric at
1.0. The scorecard records which provider actually generated the tokens. See
[Evaluation](#evaluation) for what that measures and what it does not.

## Architecture

```
  React reviewer UI (src/)             MCP host (Claude Desktop / Code)
        │ HTTP                                  │ JSON-RPC over stdio
        ▼                                       ▼
  Express API (server/)                  MCP server (src/index.ts)
  v1 pipeline: classify, grounded        search, precedent search,
  draft, citation check, abstention      single-pass triage
        │                                       │
        └──────────────────┬────────────────────┘
                           ▼
          Postgres 16 + pgvector: policy_chunks, resolved_tickets
          Ollama: nomic-embed-text (768-dim) · Anthropic or Ollama for chat

  Agent (agent/), v2: harness, bounded tool loop, token budgeter,
  tool registry, OpenTelemetry tracing, optional graph layer
        ports: ProviderAdapter · TriageServices · RunStore
        adapters: Anthropic, Ollama · pgvector services · Drizzle run store
        (agent_runs, agent_steps, token_ledger, triage_results)

  Eval sidecar (evals/, Python): trajectory and answer metrics over golden cases
  Observability (observability/): OTel collector → Jaeger + Prometheus
```

The agent package depends only on interfaces for providers, retrieval and
persistence, so its loop, budgeting and tool dispatch are tested with fakes and
no database or model. Its retrieval tools run against the same pgvector
corpora as the v1 pipeline, behind similarity floors measured against the
golden set rather than chosen (see [Evaluation](#evaluation)). The Express API
mounts its SSE route, and the reviewer UI's agent panel streams from it. See
[agent/README.md](agent/README.md).

## Repository layout

| Path | What it is |
|---|---|
| `src/components`, `src/lib` | React + Vite reviewer UI |
| `server/` | Express API, v1 LLM provider registry, Drizzle repositories, grounded drafting |
| `src/index.ts` | MCP server: tools, resources, prompt |
| `agent/` | v2 agent: harness, loop, budgeter, registry, tracing, providers, graph layer, pgvector services. Own `package.json` |
| `rag/` | Corpus schema, chunking and ingest pipeline. Own `package.json` |
| `packages/embeddings/` | The embedding client, used by the agent, the ingest pipeline, the v1 server and the MCP server: Ollama and Voyage, single and batch, with the corpus width validated |
| `evals/` | Python eval sidecar: ten metrics over 40 golden cases, plus `policy_floor.py` and `ticket_floor.py`, which measure what the retrieval thresholds can actually reach |
| `observability/` | OTel collector, Jaeger and Prometheus compose stack |
| `docs/demo.md` | End-to-end walkthrough of the running system |

## Quick start

Prerequisites: Node 20+, Docker, and [Ollama](https://ollama.com) with the
embedding model and a tool-capable chat model pulled. An Anthropic API key is
optional; without one, everything runs locally on Ollama.

```bash
ollama pull nomic-embed-text
ollama pull qwen2.5                 # or llama3.1; must support tool calling

git clone https://github.com/juubaker/BenefitsSupportTriage.git
cd BenefitsSupportTriage
cp .env.example .env                # set ANTHROPIC_API_KEY if you have one

npm ci                              # root, agent/ and rag/ — one npm workspace
npm run db:setup                    # starts Postgres (host port 5433), migrates, seeds
npm run dev                         # API on :3001, UI on the Vite URL it prints
```

Load the RAG corpora (policy chunks and resolved tickets) before using
grounded drafts or the MCP retrieval tools:

```bash
npm run db:enable --workspace rag
npm run db:migrate --workspace rag
npm run ingest --workspace rag
```

The ingest reads `DATABASE_URL` from the root `.env`, and falls back to the
compose URL when there isn't one, so this works on a fresh clone.

Then apply the agent's tables:

```bash
psql "$DATABASE_URL" -f agent/src/db/migrations/0001_triage_results.sql
```

[RUNBOOK.md](RUNBOOK.md) covers setup, configuration and troubleshooting in
depth.

## Running the other pieces

**MCP server**

```bash
npm run mcp:build
npm run mcp:inspect                 # MCP Inspector: call the tools with no LLM in the loop
```

Register it with Claude Desktop in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "benefits-support-triage": {
      "command": "node",
      "args": ["/absolute/path/to/BenefitsSupportTriage/dist/index.js"],
      "env": {
        "DATABASE_URL": "postgresql://triage:triage@localhost:5433/triage",
        "OLLAMA_URL": "http://localhost:11434"
      }
    }
  }
}
```

Or with Claude Code: `claude mcp add benefits-support-triage -- node /absolute/path/to/dist/index.js`.

| Tool | Does |
|---|---|
| `search_policies` | pgvector cosine search over `policy_chunks`, with chunk ids and similarity scores |
| `find_similar_tickets` | pgvector cosine search over `resolved_tickets` |
| `triage_ticket` | Retrieval plus a structured classification, with `retrieval_evidence` and `requires_human_review` |
| `get_eval_metrics` | Reads the eval scorecard from `EVAL_REPORT_PATH`: case pass rate, per-metric and per-bucket rates, and failing cases. Says so plainly when no suite has run |

Resources: `policy://chunk/{id}`, `ticket://{id}`, `ticket://{id}/resolution`,
`eval://latest`. Prompt: `triage_summary_for_manager`.

**Agent loop**

The agent serves `POST /api/triage` (SSE) through the Express API once its
build is present; the reviewer UI's agent panel calls it. Build it, then start
the server as usual:

```bash
npm run agent:build                     # installed already by the root npm ci
npm run dev                             # agent mounted; AGENT_ENABLED=false to skip
```

Without the build, that route answers 503 explaining how to enable it, and the
rest of the API is unaffected. To run a single ticket through the loop from the
command line instead:

```bash
cd agent
npm run smoke -- --fake                 # scripted provider, no model: checks loop mechanics
npm run smoke                           # a real model on local Ollama
npm run smoke -- --provider anthropic   # same, on Claude (needs ANTHROPIC_API_KEY)
```

The smoke script runs one ticket against a small in-memory corpus and store,
so it tests the loop and provider mechanics rather than retrieval quality.

**Tracing**

```bash
docker compose -f observability/docker-compose.observability.yml up -d
```

The agent's tracer exports OTLP to `localhost:4318` (set
`OTEL_EXPORTER_OTLP_ENDPOINT` to change it), with Jaeger at
http://localhost:16686 and span metrics in Prometheus at http://localhost:9090.
Traced runs appear there with `AGENT_TRACING=true`; the span structure is also
covered by `agent/tests/tracing.test.ts`. Tracing is off by default, which used
to mean provider errors were discarded entirely — they are now logged and
streamed regardless.

**Evals**

```bash
cd evals
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m pytest test_eval.py -q            # harness self-tests: metrics, loaders, scorecard
```

The golden set has 40 cases across base (15), multi-hop (10), adversarial (5),
budget (5) and out-of-scope (5) buckets, scored by nine deterministic metrics
(seven on the trajectory, two on the decision) and one judge-model metric.

```bash
python run.py --suite smoke   --provider anthropic   # 10 cases, deterministic only
python run.py --suite nightly --provider anthropic   # all 40, judge included
```

The runner needs a `wiring.py` (copy `wiring.example.py`) and a running app;
`AGENT_APP_URL` must point at it, and the dev server listens on 3001. A
preflight checks the database, the corpus, the app, that the agent is mounted
and that a pinned provider exists, and exits 2 — distinct from the gate's 1 —
so a run that could not start is not mistaken for a regression. Progress goes
to stderr per case, leaving stdout a clean scorecard.

`--provider` pins every run, which also disables the harness's failover, so a
provider error fails the case instead of being scored on the fallback. See
[evals/README.md](evals/README.md) and
[evals/V2_CONSOLIDATION.md](evals/V2_CONSOLIDATION.md).

## Tests

Each line is run from the repository root:

```bash
npm test                                             # web UI + Express API: 149 passed, 6 skipped
npm test --workspace agent                           # agent package: 117 passed, 1 skipped
npm test --workspace rag                             # rag package: 4
(cd agent && npx tsc --noEmit)                       # agent typecheck
npm run typecheck --workspace rag                    # rag typecheck
npm test --workspace @triage/embeddings              # shared embedder: 18
(cd evals && python -m pytest -q \
    --ignore=test_rag_metrics.py)                    # eval harness: 64
(cd agent && npm run provider-check)                 # one real call per configured provider
```

`test_rag_metrics.py` is excluded above because it needs `deepeval` installed;
drop the `--ignore` once `pip install -r evals/requirements.txt` has run.

`provider-check` is the fastest way to find out why a run is not using the
provider you expect: it prints the HTTP status and cause chain per provider,
which distinguishes a bad key (401) from a model the key cannot use (403), a
wrong model name (404), rate limiting (429) and an empty credit balance (400).

The root suite skips its Postgres integration tests unless `TEST_DATABASE_URL`
is set. CI (`.github/workflows/eval.yml`) runs three jobs: `unit` on every pull
request (typecheck, the full test suite, the eval harness self-tests — no
secrets, so forks run it too); `smoke` on every pull request to this repo (10
deterministic cases pinned to Claude, gate 1.0); and `nightly` on a 7am UTC
cron, a `v*` tag, or by hand (`gh workflow run eval.yml -f suite=nightly`), all
40 cases plus the judge metric, gate 0.95. Both gate jobs bring up Postgres
with pgvector, Ollama, a migrated database and the ingested corpus via a
composite action (`.github/actions/triage-stack`) before scoring anything, and
both fail outright — rather than silently skip — if `ANTHROPIC_API_KEY` isn't
set as a repo secret.

## Evaluation

Full nightly suite on `claude-sonnet-4-6`, pinned with `--provider anthropic`.
The first CI nightly, once the pipeline itself was proven, landed at:

| Metric | Rate |
|---|---|
| escalation_correctness | 1.00 |
| grounding_recall | 1.00 |
| loop_discipline | 1.00 |
| min_retrieval | 1.00 |
| retrieval_grounding | 1.00 |
| step_efficiency | 1.00 |
| token_budget_adherence | 1.00 |
| tool_choice_correctness | 1.00 |
| reasoning_quality (judge) | 1.00 |
| outcome_correctness | 0.975 |

Nine metrics hold at 1.0. `outcome_correctness` is the one open miss, and it's
a single case: **multihop-08** ("we're adopting — how do I add the child to
coverage, and what parental leave applies?") is labelled as two categories,
`enrollment` and `disability`, because the two asks are independent and this
taxonomy puts income replacement during leave under disability. The agent
files `enrollment` alone. Priority is correct every time; only the second
triage is missing, across three different code states (the splitting rule in
the system prompt only, a reminder restored to the tool schema, the policy
floor put back to 0.60) — so the cause is not placement and not the floor.
What's actually unresolved is a labelling question the project got wrong once
already: an earlier "splits 5/5" baseline for this case was measured *before*
it was relabelled to two categories, so passing meant filing *one* triage
against what was then a one-category label — the opposite of what it looked
like. Resolving it properly means a bisect with the label held constant, one
variable per measurement; see the comment block on `multihop-08` in
`evals/golden/multihop.yaml`. Deliberately not patched by adding this ticket's
shape as a worked example in the prompt — that would make the suite 40/40 and
the eval weaker without saying anything about the general rule.

Six of the ten multi-hop cases carry similar history: they were briefly
relabelled on the strength of one nightly run each, then five more `--case`
runs reverted three of them. The header of `evals/golden/multihop.yaml`
records the rule that came out of that (two independent questions are two
tickets; a question about the *consequence* of another question is part of
answering the first) and the process lesson it cost to learn it: measure a
label with five runs before writing it down, not after.

So `--min-pass-rate 0.95` is the honest nightly gate. Smoke is
deterministic-only, scores 10 cases, and holds 1.0.

**What the number rests on.** Every scorecard records the provider that
actually generated the tokens, read from `token_ledger` rather than from
`agent_runs.provider` — that column is set once at run start and is still
`anthropic` after a failover. The gate checks provenance before the pass rate,
because a suite that silently ran on the fallback has no pass rate worth
reporting. This matters here: for weeks every run failed over to local
llama3.1 on the first API call and nothing recorded why, so earlier scorecards
read as Claude results and were not.

A suite also now gives up after three consecutive runs that never start,
rather than exhausting the provider's error on every remaining case — the
first live CI nightly ran out of API credit at case 30 of 40 and originally
burned through the other eleven before reporting it. One bad start is noise;
three in a row is the provider, the key or the app.

**The retrieval thresholds are measured, not chosen.** `policy_floor.py` scores
each case against the `chunk_key`s its own `grounding_ids` require, from the
raw ticket text. `evals/query_probe.py` scores one arbitrary query instead,
reporting a chunk's rank as well as its score — the gap that closes, since the
agent searches with its own refined per-topic queries rather than the whole
ticket. The policy floor is **0.59**, re-measured this way after the raw-text
measurement said 0.60; the ticket floor stayed at **0.60**. Both constants live
in `agent/src/services/pg-triage-services.ts`, with the measurements in the
comments beside them, and a test pins both edges of the window they were
measured from.

**What it does not show.** `reasoning_quality` comes from a local llama3.1
judge — a different model family from the worker, which is the constraint that
matters, and free, but not a strong judge. No golden case requires
`find_similar_tickets`, so the precedent path works and is cited in live runs
but is not measured by the gate. And a suite is 40 model calls plus 40 judge
calls over twenty-some minutes: a slow or rate-limited provider shows up as
the same "run never started" signal as a dead one, so a tighter rate limit on
the account would read identically to an outage.

## Status

In place: the v1 reviewer pipeline, the MCP server, the v2 agent mounted at
`POST /api/triage` with measured retrieval floors, the eval harness with a
wired judge, and CI running both eval gates end to end — composite action,
Ollama, dual-model pull, migrations, ingest, a live app, and a passing nightly
(0.975, floor 0.95). Open:

- **multihop-08.** The one documented miss — see
  [Evaluation](#evaluation). Needs a bisect with the label held constant, not
  another guess at the prompt.
- **A stronger judge.** `judge_client.make_judge_call` is the single swap
  point; llama3.1 is the honest free option, not the best one.
- **Consolidating retrieval.** Embedding and vector search still exist in
  `server/rag`, `rag/lib` and `src/` alongside `agent/src/services`, which will
  replace them.
- **One schema.** `server/db`, `rag/db` and `agent/src/db` each have their own
  Drizzle schema and migrations, to be merged into one journal.
- **Retrieval tool overlap.** The MCP server's `search_policies` and
  `find_similar_tickets` keep their own SQL, which exposes `plan_type`
  filtering, resource URIs and corpus size that the agent's services do not.
  Worth reconciling, but not by dropping those fields.
- **Vitest 5 alignment** across both packages, which clears the remaining
  advisories and unblocks the npm workspace. Vitest 3 at the root against 4 in
  `agent/` is why the packages install separately.
- **`rag/db/client.ts`** reads `DATABASE_URL` with no dotenv loading and no
  default, so a fresh shell gets a confusing ECONNREFUSED on port 5432.
- **Root tests in CI.** The web UI and Express suite runs locally but not yet
  in the workflow.

## Further reading

- [TECH_SPEC.md](TECH_SPEC.md): goals, taxonomy, design decisions
- [RUNBOOK.md](RUNBOOK.md): setup and operations
- [agent/README.md](agent/README.md): the agent package and its ports
- [evals/README.md](evals/README.md): evaluation approach
- [docs/demo.md](docs/demo.md): walkthrough
- [RUNBOOK-integrated.md](RUNBOOK-integrated.md): identical to RUNBOOK.md today (historically a separate doc; worth merging into one file rather than keeping two in sync by hand)

## License

See [LICENSE](LICENSE).
