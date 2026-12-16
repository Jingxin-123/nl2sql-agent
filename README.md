# NL2SQL Data Analyst Agent

Ask a MySQL database questions in plain language: the agent writes the SQL, executes it safely, and returns charts.

A **function-calling NL2SQL agent** built around four problems: SQL accuracy, safe execution, self-recovery from errors, and usable results.

**English** · [简体中文](docs/README.zh-CN.md)

![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-teal)
![MySQL](https://img.shields.io/badge/MySQL-8.0-orange)
![License](https://img.shields.io/badge/license-MIT-green)

## Demo

Screenshots are from the real web UI against the bundled `nl2sql_shop` dataset
(UCI Online Retail II, 12 tables), model `glm-5.3-flashx`.

**A metric question** — the agent pulls the metric definition from the semantic layer, writes the SQL, and returns a number card.

![Metric question](docs/screenshots/01-chat-overview.png)

**A Top-N question** — answer, the executed SQL, a bar chart, and the result table.

![Top-N question](docs/screenshots/02-refund-top-countries.png)

**The tool trace** — every tool call with its latency and a preview of what it returned.

![Tool trace](docs/screenshots/03-tool-trace.png)

## Table of Contents

- [Architecture](#architecture)
  - [Why the tools are atomic](#why-the-tools-are-atomic)
  - [Explicit planning (S2, off by default)](#explicit-planning-s2-off-by-default)
  - [Semantic layer (QuerySpec)](#semantic-layer-queryspec)
  - [Multi-step (S4): probing queries, not a data pipeline](#multi-step-s4-probing-queries-not-a-data-pipeline)
  - [Failure classification (S3)](#failure-classification-s3)
  - [Multi-turn: four layers of inheritance](#multi-turn-four-layers-of-inheritance)
- [Tech Stack](#tech-stack)
- [Quick Start](#quick-start)
- [API](#api)
- [Project Structure](#project-structure)
- [Safe Execution](#safe-execution)
- [Error Self-Recovery](#error-self-recovery)
- [Engineering Notes](#engineering-notes)
- [Testing](#testing)
- [Evaluation](#evaluation)
- [Known Limitations](#known-limitations)
- [License](#license)

## Architecture

```mermaid
flowchart TD
    Q["User question (multi-turn)"] --> AUTH["JWT auth<br/>missing token → 401"]
    AUTH --> SESS["Session layer<br/>session.py"]
    SESS --> RW["Query rewrite<br/>resolve references into a standalone question"]
    RW --> CACHE{"Semantic cache<br/>cache.py"}
    CACHE -->|hit| OUT
    CACHE -->|miss| ROUTE{"Agent orchestration<br/>route by complexity"}
    ROUTE -->|"single table, first turn"| FAST["Fast path<br/>retrieve + generate in one call"]
    ROUTE -->|"PLANNER_MODE=auto, complex question"| PLAN["Explicit plan<br/>validated retrieval steps, ≤2 probes"]
    ROUTE -->|"multi-table / multi-turn / debug"| LOOP["Function calling loop"]
    PLAN --> LOOP
    FAST -->|failure| LOOP
    LOOP --> TOOLS["6 atomic tools<br/>the model composes them freely"]
    TOOLS --> EXEC{"execute_sql<br/>sqlglot AST check, read-only account"}
    EXEC -->|error| FAIL["Failure classification<br/>failure.py"]
    FAIL -->|execution class| REPAIR["repair_sql<br/>max 2 attempts"]
    FAIL -->|information class| REPLAN["Re-plan retrieval<br/>max 1 attempt"]
    REPAIR --> EXEC
    REPLAN --> LOOP
    EXEC -->|success| CHECK["Result self-check<br/>result_check.py"]
    CHECK --> CHART["Result layer<br/>number / line / bar / table"]
    CHART --> OUT["Answer + SQL + table or chart<br/>tool trace + token usage"]
```

| Tool | What it returns |
| --- | --- |
| `list_tables` | Table catalog: name, comment, row count, column list — filterable by keyword |
| `describe_table` | Full DDL of one table (no column trimming), plus joinable tables, JOIN conditions and cardinality notes |
| `get_metric` | Metric definition: definition, formula, synonyms, dependent tables |
| `sample_column` | Real value distribution of a column (confirm enums, time formats, outliers) |
| `execute_sql` | Built-in sqlglot AST validation (SELECT only), read-only execution, automatic LIMIT, timeout |
| `repair_sql` | Rewrites a failing query by error type (max 2 attempts) |

### Why the tools are atomic

Retrieval used to be a single `search_schema(question)` call. It is now four steps:
browse the catalog, describe one table, fetch a metric definition, sample column values.
The granularity of a tool's arguments is the ceiling of the plan the model can express —
if the only thing it can pass in is a question string, it cannot express an intermediate
intent such as "first check whether `refund` has an `amount` column". It can only accept a
pre-assembled context, and it has no way to notice that a table is missing.

The `generate_sql` tool was removed: it called the LLM internally, which meant nesting a
sub-call inside the main loop, while writing SQL is exactly what the main model should do
once it holds the schema. The main model now hands SQL straight to `execute_sql` — one
nested call and one round trip fewer. The single-table fast path still uses its own
generation call, because that is a hard-coded pipeline that never enters the tool loop.

### Explicit planning (S2, off by default)

`app/planner.py` lifts "what do I need to look at to answer this correctly" out of the
loop and turns it into a structured object produced by a single call, then executed in
dependency order:

```json
{"steps": [{"id": "s1", "tool": "describe_table", "args": {"table": "orders"},
            "deps": [], "goal": "confirm the amount and status columns of orders"}]}
```

Four constraints, each forced by a concrete failure mode:

- **JSON + Pydantic only.** A free-text plan cannot be validated, and validation is the
  hard benefit of explicit planning over an implicit loop: unknown tools, missing required
  arguments, dependency cycles and step overflow are all rejected before anything runs,
  instead of after a call fails.
- **The plan covers retrieval only, never SQL writing.** SQL needs the DDL, and the plan is
  produced before the DDL is seen; asking the planner to write SQL means asking it to guess
  the schema first.
- **A non-existent table name is not rejected.** That is a factual error, and
  `describe_table` returns candidates so the model can correct itself. Hard-rejecting it at
  the planning layer turns a recoverable hallucination into an outright failure.
- **Execution still returns to the tool loop.** If the plan missed a table, the model can
  fetch it; if the plan is unusable, it falls back, costing one planning call rather than
  becoming a single point of failure. Plan results are fed to the loop as a system message,
  otherwise the model re-queries tables it already looked at.

Configuration: `PLANNER_MODE=off|auto|always` (default `off`), `PLANNER_MAX_STEPS=6`
(default). Planning runs with `reasoning_effort=high` while execution steps stay at
`minimal` — the only place in the chain where reasoning effort is raised.
**Off by default is deliberate**: the planning path costs one extra LLM call, and its
benefit has to be demonstrated with `python scripts/evaluate.py --mode P` against mode D,
not shipped because it "looks more like an agent".

### Semantic layer (QuerySpec)

The retrieval layer only answers "which tables should I look at", and the generation layer
only sees DDL and metric text. Nothing between them represented *which metric this
sentence computes, along which dimension, over what period, how many rows* — all of it
floated in natural language and was re-inferred by the model every turn. That makes three
things impossible: results cannot be validated, multi-turn state cannot be inherited, and
plans cannot be decomposed.

`app/semantics.py` turns it into a `QuerySpec`:

```
intent / metric / dimensions / filters / time / order_by / limit / warnings
```

Parsing is **dictionary first, LLM as fallback, whitelist as the gate**: whatever the
vocabulary can settle is settled (reproducible, free); the model is consulted only when a
question looks analytical but matched nothing, and its output is discarded entirely unless
the metric name exists in `metrics.yaml` and the dimension name exists in `dimensions`.

```mermaid
flowchart LR
    Q["Question"] --> PARSE["semantics.py<br/>dictionary first, LLM fallback,<br/>whitelist gate"]
    PARSE --> SPEC["QuerySpec<br/>intent / metric / dimensions<br/>filters / time / order_by / limit"]
    SPEC --> R["Retrieval<br/>metric and dimension tables<br/>become anchor_tables"]
    SPEC --> G["Generation<br/>rendered as a system message:<br/>metric definition, dimension column,<br/>time range, Top-N"]
    SPEC --> P["Planning<br/>the plan is built around the spec;<br/>compare / trend / ratio / distribution<br/>get a decomposition hint"]
```

Deliberate trade-offs:

- **Uncertain values are marked as unconfirmed, not guessed.** "Only the UK" gives a value
  but not a column; it is rendered with a `field unconfirmed` marker so the model samples the
  column first. A wrong filter produces numbers that look plausible and are wrong — the
  most expensive failure mode in NL2SQL.
- **The time anchor is configurable** (`SEMANTIC_TIME_ANCHOR`). The demo dataset ends on
  2011-12-09; anchored to today, "last month" would always be empty. It defaults to `data`
  (the last day present in the data); switch it to `today` for a live business database.
- **Ask back when nothing matches.** A clarifying question is only asked when not a single
  token matches a table name, column name or comment (`clarify=true`), so ordinary
  questions like "how many orders are there" are not blocked.
- **One switch rolls it back**: with `SEMANTIC_PARSE=false` the parse result is empty and
  behaviour returns to the plain-text chain.

### Multi-step (S4): probing queries, not a data pipeline

Plans may contain a `query_sql` step, but its purpose is deliberately narrow: **learn the
shape of the data, never compute the final answer**. Three legitimate uses — confirm
magnitude (`COUNT(*)`), confirm the value set (`GROUP BY … LIMIT 10`), confirm the time
range (`MIN/MAX`).

Why not chain several SQL statements:

- The runtime account is **read-only**, so `CREATE TEMPORARY TABLE` is rejected by
  `validate_sql`; intermediate results have nowhere to land and be joined back.
- The deliverable must be **one** SQL statement that can be shown and reviewed. Numbers
  computed during planning have no SQL to inspect, so the user cannot verify them.
- When multi-stage aggregation really is needed, the right move is for the main model to
  fold the subqueries into CTEs inside that single statement.

Intermediate results therefore enter the context only as facts
(`[subquery q1] … single value 36594`) for the model to reason about; they never carry
data. Three implementation lines:

- **Two independent budgets**: `PLANNER_MAX_STEPS` counts retrieval steps only, while
  `PLANNER_MAX_QUERIES` (default 2) counts probe queries separately. Merging them would let
  "probe the data once more" eat the budget for "look at one more table", and a missing
  table costs far more than a missing probe.
- **A failed probe does not abort the plan**: only that one fact is dropped and the rest of
  the retrieval continues. The failure is labelled "not a fact, do not cite" — "execution
  failed" and "0 rows" look too similar in text, and without an explicit distinction the
  model reads "cannot query" as "not in the database".
- **Intermediate results never enter `result`**: only the final statement's rows are
  returned to the frontend, otherwise the chart would plot the probe's numbers.

The re-planning path (S3) **does not allow** `query_sql`: after a failure what is missing is
schema, and querying data can itself fail, adding a new failure point to the recovery path.
`max_queries=0` is rejected at the validation layer, so no extra filter is needed.

### Failure classification (S3)

`repair_sql` assumes "the plan was right, the SQL was wrong". The most expensive failures
are exactly the ones where that does not hold: retrieval missed `orders`, so the SQL has no
such table to join; rewriting `Unknown column 'amount'` into another column name makes the
query run while the numbers stay wrong — the syntax was fixed, the information was missing.

`app/failure.py` splits failures into three families, pure mapping, no model call:

| Family | Typical errors | Action |
| --- | --- | --- |
| `execution` | Syntax error, type error, timeout, blocked by the safety check, ambiguous column without alias, missing GROUP BY / Top-N | `repair_sql` rewrites the SQL (max 2 attempts) |
| `information` | Table not found, column not found, empty result, ratio out of range, unclear metric definition | Re-plan retrieval (max `MAX_REPLANS`, default 1) |
| `none` | The read-only account lacks permission | Stop and let the model say so honestly, instead of burning repair attempts |

Re-planning shares `parse / validate / execution_order` with S2 and still produces a
retrieval-only plan. The only difference is two extra inputs: **the failure reason** and
**the tables already described**. Without the reason, the planner just reproduces the
original plan; without the list of tables already seen, it starts by re-querying them — and
re-planning degenerates into a more expensive retry. Newly fetched schema is merged into the
tool results and accumulates in the context, so the model rewrites on the next turn. The
classification is recorded in `steps[].failure` of the trace, and the response carries a
`replans` counter.

### Multi-turn: four layers of inheritance

The hard part of multi-turn is not remembering the conversation, it is deciding **what to
inherit**. Each layer owns one thing, and each fails with a different symptom:

| Layer | What it inherits | Symptom when missing |
| --- | --- | --- |
| Reference resolution `rewrite.py` | Expands "what about its repurchase rate" into a standalone question | Retrieval and generation receive half a sentence and pick the wrong tables |
| Semantic inheritance `semantics.resolve` | The previous `QuerySpec` as the base to merge into | Changing the metric works, adding a filter silently drops |
| SQL inheritance `prev_sql` | The previous working SQL, injected into the generation prompt | Every turn rewrites from scratch; changing one thing means rewriting everything |
| Table anchoring `anchor_tables` | Tables used last turn are force-merged into the retrieval candidates | A follow-up contains no table name, so retrieval never selects that table |

The fourth layer was added from measurements, after a counter-intuitive result: `prev_sql`
was already in the generation prompt, yet **the produced SQL was identical with and without
it**. The root cause was not on the generation side — a follow-up like "only the UK"
contains no table name, so retrieval never ranked `orders` into the context; the model saw
`prev_sql` mentioning a table that "does not exist", concluded it was unusable, and started
over.

Both constraints on anchored tables exist to avoid introducing new problems:

- **Guarantee presence, never ranking.** If anchored tables participated in scoring, a table
  used last turn but irrelevant now would push out the table that should be selected — the
  same class of error as "column synonyms participating in table selection cause missed
  tables".
- **No column trimming** (`slice_ddl(full_tables=...)`). Drop one column and the model
  concludes the field from last turn does not exist, so it abandons incremental edits.
  Saving a few dozen tokens costs a full rewrite.

With `anchor_tables` left at its default `None`, retrieval behaves byte-for-byte as before,
so single-turn evaluation is unaffected.

## Tech Stack

| Layer | Choice | Notes |
| --- | --- | --- |
| LLM | Any OpenAI-compatible endpoint with tool calling | `.env.example` defaults to Volcano Ark (`doubao-seed-evolving`); the evaluation below was run with `glm-5.3-flashx` |
| Language | Python 3.10+ | Verified locally on 3.10.9 |
| Agent orchestration | Native OpenAI tools API + hand-written agent loop | No LangChain; the orchestration logic is fully controllable |
| Web framework | FastAPI | Automatic Swagger docs |
| Database | MySQL 8.0 | Real e-commerce data from UCI Online Retail II, 12 tables |
| SQL validation | sqlglot | AST whitelist, injection defence, automatic LIMIT |
| Cache | Redis | Semantic cache, degrades automatically when unavailable |
| Auth | JWT (pyjwt) | Login exchanges credentials for a token; endpoint-level dependency |
| Frontend | Vanilla JS + ECharts (vendored locally) | Table + line / bar / number card |
| Tests | pytest | Covers semantic layer, retrieval, atomic tools, planning, multi-step, failure classification, result checking, auth, cache, sessions, charts, multi-turn |
| Deployment | Docker Compose (app + mysql + redis) | Also runs locally without Docker |

## Quick Start

### 1. Initialize the database

```bash
# Edit .env and fill in:
#   DB_ADMIN_PASSWORD=your MySQL root password
#   LLM_API_KEY=your LLM API key (model defaults to doubao-seed-evolving)
#   AUTH_PASS=login password (leave empty to disable authentication)

python -m venv .venv
# Windows:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
source .venv/bin/activate

pip install -r requirements.txt

# Create the schema and the read-only account (see data/SHOP_DATASET.md for the tables)
mysql -uroot -p < data/init_shop.sql
# Load the real data (UCI Online Retail II, ~37k orders / ~800k line items)
python scripts/import_online_retail.py
```

### 2. (Optional) Start Redis

```bash
redis-server --port 6379
# Optional: without it the cache degrades to disabled
```

### 3. Run the service

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

- Query UI: <http://127.0.0.1:8000>
- Swagger docs: <http://127.0.0.1:8000/docs>
- Health check: <http://127.0.0.1:8000/health>

### 4. Query with authentication

```bash
# 1) Log in to get a token
curl -X POST http://127.0.0.1:8000/api/login -H "Content-Type: application/json" \
  -d '{"username":"admin","password":"your AUTH_PASS"}'

# 2) Query with the token
curl -X POST http://127.0.0.1:8000/api/query -H "Content-Type: application/json" \
  -H "Authorization: Bearer <token>" \
  -d '{"question":"monthly sales","session_id":"optional, reuse it for follow-ups"}'
```

> When `AUTH_PASS` is empty, authentication is disabled and `/api/query` can be called
> anonymously (only recommended for internal debugging).

### Docker Compose

```bash
cp .env.example .env   # fill in LLM_API_KEY / DB_ADMIN_PASSWORD / AUTH_PASS / JWT_SECRET
docker compose up -d   # MySQL runs data/init_shop.sql on first start
docker compose exec app python scripts/import_online_retail.py   # load the UCI data
```

## API

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| POST | `/api/login` | No | Exchange credentials for a JWT (valid for 1 day) |
| POST | `/api/query` | Yes | Natural-language query; returns answer + SQL + result table + chart + trace |
| POST | `/api/session/reset` | Yes | Clear the session history |
| GET | `/api/schema` | No | Database schema overview |
| GET | `/api/cache/stats` | No | Cache hit statistics |
| GET | `/api/session/stats` | No | Session count and capacity |
| GET | `/health` | No | Database / LLM / Redis / auth status |

## Project Structure

```
nl2sql-agent/
├── app/
│   ├── main.py              # FastAPI entry: login, query, sessions, stats
│   ├── agent.py             # Orchestration: fast path / explicit plan / function calling loop
│   ├── semantics.py         # Semantic layer: question -> QuerySpec (metric/dimension/filter/time/Top-N)
│   ├── planner.py           # Explicit plan: validated retrieval steps, executed by dependency
│   ├── schema_tools.py      # Atomic retrieval tools: list_tables / describe_table / get_metric / sample_column
│   ├── schema_retriever.py  # Schema retrieval: semantic-layer synonym scoring + anchored tables
│   ├── schema_kb.py         # DDL knowledge base (real foreign keys / JOIN closure / slicing by query terms)
│   ├── sql_tools.py         # sqlglot AST safety check + execution + result serialization
│   ├── failure.py           # Failure classification: execution / information / none
│   ├── repair.py            # Targeted SQL rewrite by error type
│   ├── result_check.py      # Result self-check + value-by-value comparison (shared by evaluation and runtime)
│   ├── chart.py             # Chart type decision + chart data construction
│   ├── cache.py             # Redis semantic cache (degradable)
│   ├── auth.py              # JWT issuing and verification
│   ├── session.py           # Multi-turn sessions (LRU + TTL, stores history / sql / spec)
│   ├── rewrite.py           # Query rewrite: reference resolution
│   ├── llm.py               # LLM client (OpenAI SDK compatible)
│   ├── db.py                # Read-only account connection
│   ├── config.py            # pydantic-settings configuration
│   ├── schemas.py           # Pydantic models
│   └── static/
│       ├── index.html       # Query UI (chart / table / tool trace)
│       ├── login.html       # Login page
│       └── vendor/echarts.min.js  # Vendored ECharts, works offline
├── data/
│   ├── init_shop.sql        # Schema (12 tables) + read-only account grants (current)
│   ├── SHOP_DATASET.md      # Dataset notes: field provenance (real / derived / simulated), known dirty data
│   ├── metrics.yaml         # Semantic layer: metric definitions / synonyms / historical SQL
│   ├── schema_kb.json       # Schema snapshot (rebuild with scripts/build_schema_kb.py)
│   └── init.sql             # Legacy: the old 5-table nl2sql_demo, deprecated, do not run
├── docs/
│   ├── PROMPTS.md           # Prompt design notes
│   ├── eval_report.md       # Latest evaluation report (no result rows)
│   ├── README.zh-CN.md      # Chinese README
│   └── screenshots/         # Demo screenshots used in this README
├── tests/
│   ├── conftest.py
│   ├── test_set.json        # 60-case evaluation set (easy 21 / medium 23 / hard 16), written against nl2sql_shop
│   └── test_*.py            # retrieval / knowledge base / SQL validation / result judging / orchestration /
│                            # fast path / multi-turn / semantic layer / atomic tools / planning / multi-step /
│                            # failure classification / cache / auth / sessions / charts
├── scripts/
│   ├── import_online_retail.py  # Load UCI Online Retail II into 12 tables
│   ├── build_schema_kb.py   # Rebuild data/schema_kb.json
│   ├── evaluate.py          # Ablation evaluation A/C/D (value-by-value metric)
│   ├── self_check.py        # Full self-check
│   └── init_db.py           # Legacy: seeding script for the old nl2sql_demo, deprecated
├── .env.example / .env      # Configuration (.env is not committed)
├── requirements.txt
├── Dockerfile / docker-compose.yml / .dockerignore
├── LICENSE
└── README.md
```

## Safe Execution

Defense in depth — six independent layers:

1. **AST whitelist**: sqlglot parses the statement; only SELECT is allowed, every write statement and multi-statement input is rejected
2. **Dangerous function blocking**: SLEEP / BENCHMARK / LOAD_FILE / GET_LOCK and friends
3. **Automatic LIMIT**: queries without one get `LIMIT 1000`
4. **Read-only account**: the runtime uses `nl2sql_readonly`, which only has SELECT — even if validation were bypassed, nothing can be written
5. **Timeout protection**: 5s connect / 10s read
6. **Endpoint authentication**: `/api/query` requires a Bearer token; credentials are compared in constant time

## Error Self-Recovery

| Error type | Repair strategy |
| --- | --- |
| Syntax error | Rewrite based on the reported position |
| Table not found | Fuzzy-match real table names (substring + edit distance) |
| Column not found | Recall candidate columns + synonym mapping (`metrics.yaml`) |
| Ambiguous column | Prompt to add a table alias |
| Timeout | Simplify the query |

The rewrite prompt includes the original question, the error type, the relevant DDL and the
previous SQL. At most 2 attempts; if it still fails, the agent answers that it cannot
understand and asks for a different phrasing.

## Engineering Notes

**How is the cache key designed?** `nl2sql:v1:` plus the normalized question (lowercased,
whitespace and punctuation stripped). The version prefix means a prompt or generation
change invalidates everything by bumping one string. Only successful answers are cached,
never failures. If Redis is unreachable, a 1s timeout plus a 30s cooldown degrades the
cache to disabled.

**Why do follow-up turns skip the cache?** A follow-up depends on the conversation: the
same "its repurchase rate" refers to different entities in different sessions, so keying on
the raw question would cross-contaminate answers. The cache is therefore enabled for
first-turn questions only.

**Why is reference resolution a separate step?** Both retrieval and SQL generation need a
complete, reference-free question. Stuffing the history into the tool loop pollutes the
tool-call context and raises token cost. One lightweight call collapses the question into a
standalone sentence, and the rest of the chain handles only that sentence.

**Why is authentication a dependency?** `Depends(auth.require_user)` means a new protected
endpoint costs one line. The token carries only `sub` and the expiry — no permissions or
other volatile information.

**Why normalize results?** MySQL returns DECIMAL as `Decimal` and DATETIME as `datetime`,
neither of which can be JSON-serialized for the frontend or written to Redis
(`json.dumps` raises).

## Testing

```bash
python -m pytest -v          # case count is whatever pytest collects
python scripts/self_check.py # safety whitelist / error classification / retrieval / test set structure
```

## Evaluation

```bash
python scripts/evaluate.py            # 60 cases × 3 modes
python scripts/evaluate.py --mode D   # full version only
python scripts/evaluate.py --limit 5  # quick smoke test
```

| Mode | Configuration | What it measures |
| --- | --- | --- |
| A | Bare prompt, ask the LLM directly | Baseline accuracy (table and column name hallucination) |
| C | A + schema retrieval | Whether retrieval improves accuracy |
| D | C + agent orchestration + error self-recovery | How much orchestration and self-recovery recover |

Results are written to `evaluation_report.json` (a local run artifact, not committed). The
most recent complete run is summarized in
[`docs/eval_report.md`](docs/eval_report.md).

### Measured results (nl2sql_shop, 60 cases, 2026-11-28)

> Metric: **result sets equal value by value** (order-insensitive, numeric tolerance 1e-6,
> plus a ROUND precision tier). Single-mode run of the full version (D), model
> `glm-5.3-flashx`, 7.3 s per question on average.

| Metric | Value | Notes |
| --- | --- | --- |
| Executable rate | 100% (60/60) | Every SQL ran; 0 execution failures |
| **Accuracy (strict)** | **63.3%** (38/60) | Result set equals gold value by value |
| Accuracy (lenient) | 90.0% (54/60) | Additionally counts 16 cases with extra columns whose values are all correct |
| Legacy metric (row count only) | 96.7% | **Inflates accuracy by 33.3 percentage points** |

By difficulty (strict metric): easy 71.4% (21 cases) / medium 69.6% (23) / hard 43.8% (16).

**Why the value-by-value metric is mandatory**: 24 of the 60 gold results have a single
row, so `SELECT 1` would be judged correct under a row-count metric. Of the legacy 96.7%,
33.3 percentage points come from "the row count happened to match while the content was
wrong" or from extra columns. Tightening the metric puts the real accuracy at 63.3% — a
number that describes the system better than a flattering 96.7%, and points at where the
work is (hard cases at 43.8% are the main loss).

> The A / C / D ablation has not been re-run on `nl2sql_shop` with the value-by-value
> metric, so no three-way comparison table is given here. `scripts/evaluate.py` runs A/C/D
> by default; running it yields the separate contributions of retrieval and orchestration.

## Known Limitations

- **Metric dependencies are still parsed from the `formula` text.** Synonyms already feed
  scoring (`synonym_targets`), but which table a vocabulary
  entry maps to depends on whether `_tables_in` recognizes a table inside the formula — and
  it only recognizes `SUM(orders.amount)` and `FROM orders`. A formula written as a bare
  column or in plain words (e.g. "orders >= 2") yields no table, so the term maps to
  nothing. The fix is an explicit `tables:` field per metric, falling back to parsing.
- **A keyword-matched primary table can still be missed.** Metric dependencies and anchored
  tables are guaranteed entry (`anchor_tables`), but a primary table matched purely by
  keyword that falls outside `top_n` cannot be recovered — `join_closure` only adds bridge
  tables, never primary ones.
- **The effect of anchored tables is not yet measured.** The code is wired, but an A/B run
  confirming that the second turn's SQL actually differs from the first has not been done.
  That is the only evidence that multi-turn is truly connected, so it cannot be called
  solved before it runs.
- **The ablation comparison is pending.** Only the single-mode D run is reported above. The
  A / C / D comparison has not been run on `nl2sql_shop` with the value-by-value metric, so
  the separate contributions of retrieval and orchestration have no numbers yet.
- **The single-table fast path has limited coverage.** It only applies to first-turn,
  single-table, non-debug questions; multi-table questions and follow-ups still go through
  the agent tool loop, an order of magnitude slower.
- **Explicit planning is not validated by evaluation.** `planner.py` and `--mode P` are in
  place, but `PLANNER_MODE` defaults to `off`. Plan validity rate, average steps, and the
  accuracy/latency delta of P versus D all need a 60-case run before deciding whether to
  switch to `auto`.
- **The benefit of failure classification is not quantified.** `failure.py` and re-planning
  are wired in, but whether D-mode accuracy improved, how many cases re-planning rescued and
  how many tokens it cost all require a 60-case run. The classification rules themselves may
  misfire and need a manual review on `steps[].failure`.
- **Multi-step has no test set.** `query_sql` is wired into planning and orchestration, but
  all 60 cases are single-hop, so the set structurally cannot answer questions about
  year-over-year, period-over-period or share-within-Top-N. Without a multi-step test set,
  whether `PLANNER_MAX_QUERIES=2` should be enabled — and whether it pays off — cannot be
  answered with numbers. This is the only hard gap left from S4 and the precondition for any
  multi-step benefit.
- **The semantic layer only covers concepts already in the vocabulary.** Dimensions come
  from the `dimensions` section of `metrics.yaml`, metrics from `synonyms`. New jargon still
  misses; it now degrades to "metric not recognized" instead of silently picking the wrong
  table. The next step is mining dimension vocabulary out of column comments.
- **Multi-turn inheritance is decided by whether a field is empty.** Switching metric,
  adding a filter and changing the time range all work, but a user cannot express *clearing*
  a condition ("never mind the UK"); it is treated as a new question.
- **Plans do not yet decompose from the spec.** The spec reaches the planning prompt and
  `compare/trend/ratio` get a decomposition hint, but plans still only produce "retrieval +
  probes"; how multiple sub-goals combine into one SQL statement is left to the main model.
  Mapping sub-goals onto CTEs is the next step.
- **Session state lives in process memory.** Multi-replica deployment needs Redis.

## License

[MIT](LICENSE)
