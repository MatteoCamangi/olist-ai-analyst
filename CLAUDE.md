# Olist AI analyst

## Goal
Build and evaluate AI analyst agents on the Olist e-commerce dataset (DuckDB + dbt). Stages: dbt models, metric docs, a question set with a grader (evals), an analyst agent, a reviewer agent, a pipeline that joins them, a presenter and dashboard.

## Architecture
- Data: dbt builds raw -> staging -> intermediate -> marts in warehouse.duckdb. Agents query the `marts` schema only (or `raw` in the raw-scope ablation).
- Analyst (agent/analyst.py, brief agent/BRIEF.md): one model with one read-only `run_sql` tool (agent/sandbox.py). Answers in the format of evals/ANSWER_FORMAT.md.
- Reviewer (agent/reviewer.py, brief agent/REVIEWER_BRIEF.md): one model call, no tools. Reads question, answer_schema, response and the analyst's queries with results, and returns approve, revise or reject with findings. It cannot query the warehouse and it shares its docs (docs/metrics.md, ANSWER_FORMAT.md) with the analyst, so it cannot catch errors those docs do not cover.
- Pipeline (agent/pipeline.py): analyst -> reviewer -> on revise or reject one retry with the findings fed back -> still not approved (or reviewer failure) -> `needs_human_review`: the answer is withheld and a fixed message with no figures goes out.
- Live demo (app/ask.py, Streamlit): runs the pipeline as a subprocess for one question and shows the result. Public mode (default) shows saved examples from demos/ and limits live questions; owner mode (`DEMO_MODE=owner`) has no limits and saves examples. It passes the pipeline only the environment it needs, shows all model text as plain text, never stores visitor questions, and never reads gold SQL, answer keys or hidden files.
- Evals: evals/ (questions.yaml, grader, runner, gold queries) for the analyst and the pipeline; evals/reviewer/ for the reviewer.

## Workflow
- Models, YAML and docs are drafted by the maintainer. The agent reviews them, runs checks and prepares commits.
- Report problems with file, line and reason, and propose fixes in the message. Edit a file only when the file and the change are named.
- The agent may run dbt, the validation queries and git on feature branches. Do not push: the maintainer pushes, opens pull requests and merges. Work on a branch, one pull request per branch.
- Never modify data/raw or the raw schema, and never delete warehouse.duckdb.

## Environment
- Activate with `source .venv/bin/activate`; `pip install -r requirements.txt`. Run dbt from dbt/ (`dbt deps` once). dbt Core 1.12 with the duckdb adapter (staying on v1).
- DuckDB allows one writer. On a lock error run `pkill -f ipykernel_launcher`.
- Checks from the repo root: `python sql.py "<sql>"` or `python sql.py sql/validation/<file>.sql`.
- Use `dbt build` (runs models and tests in order). Use `--select` for the models being changed.
- Agents need `OLIST_AGENT_API_KEY` in the shell. Never print it or commit it. The analyst replaces it with `[redacted]` in everything it returns to the model or prints as an error.
- The run_sql tool (agent/sandbox.py) assumes hostile SQL: read-only connection with files, network, extensions and settings locked; one SELECT or WITH of at most 20,000 characters; memory, time, column and output limits; no `getenv`, `current_setting` or `getvariable`; absolute paths scrubbed from errors. DuckDB's memory limit does not cover one huge value built by a single function such as `repeat()`, so a hosted app should also set a container memory limit.
- Agent environment variables (unset or empty means the default; an invalid value exits 2 before any API call):

| Variable | Values | Meaning |
|---|---|---|
| `ANALYST_MODEL` | `claude-*`, default claude-sonnet-5-5 | analyst model |
| `ANALYST_DOCS` | `full` (default), `schema`, `none` | documents in the analyst prompt |
| `ANALYST_BRIEF` | `full` (default), `minimal` | `minimal` drops the rules section of BRIEF.md |
| `ANALYST_SCOPE` | `marts` (default), `raw` | schema the sandbox reads; `raw` needs `ANALYST_DOCS=none` |
| `ANALYST_MEMORY_LIMIT` | e.g. `512MB`, `2GiB` (default `2GiB`, minimum `64MiB`) | DuckDB memory limit of the run_sql tool; set it lower where the app has little RAM. Not an ablation: no prompt change, not in the USAGE line |
| `OLIST_DB_PATH` | file path; default `warehouse.duckdb` in the repo root; a relative path is resolved against the repo root | DuckDB file the run_sql tool opens. A hosted copy uses the marts-only `demo/warehouse.duckdb` (the file name must stay `warehouse.duckdb`: the sandbox allows only that catalog; the raw scope does not work on it). Not an ablation; the app passes it to the pipeline |
| `ANALYST_FEEDBACK_FILE` | file path | text appended to the user message (the pipeline's retry feedback) |
| `REVIEWER_MODEL` | `claude-*`, default claude-sonnet-5-5 | reviewer model |
| `PIPELINE_MAX_RETRIES` | integer, default 1 | retries after revise or reject |
| `PIPELINE_RESULT_FILE` | file path | side file with the handoff for withheld answers (default `pipeline_results/`, gitignored) |
| `AGENT_TRACE_FILE` | file path | JSON-lines trace of the analyst's events |
| `DEMO_MODE` | `public` (default), `owner` | app/ask.py only, not an agent setting: owner mode has no limits and can save examples to demos/ |
| `DEMO_DAILY_CAP` | integer, default 10 | app/ask.py public mode: live questions per UTC day for everyone, counted in memory; an invalid value means 10 |

## Running
From the repo root with the venv active. Details and flags: evals/README.md and evals/reviewer/README.md.
- Build: `cd dbt && dbt build`.
- Gold answers: `python evals/check_gold.py`.
- Analyst eval (dev): `python evals/run_eval.py --split dev --label <label> --agent-cmd "python agent/analyst.py"` (`--questions q001,q014` for a subset).
- Reviewer eval (dev cases): `python evals/reviewer/run_reviewer_eval.py --label <label>`.
- Pipeline eval (dev): `python evals/run_eval.py --split dev --label <label> --agent-cmd "python agent/pipeline.py"`.
- Hidden runs: the same commands with `--split hidden ... --confirm-hidden`, only under the rules below.
- Demo database (marts only, for hosting): `python scripts/export_demo_db.py` writes `demo/warehouse.duckdb` (`--overwrite` to replace it); rerun it after every `dbt build`.
- Live demo: `streamlit run app/ask.py` (`DEMO_MODE=owner` for owner mode; live questions cost about $0.15 each).
- Tests (no API calls): `python agent/test_agent.py`, `python agent/test_sandbox_lockdown.py`, `python app/test_ask.py`, `python agent/test_pipeline.py`, `python evals/test_grader.py`, `python evals/test_runner.py`, `python evals/reviewer/test_cases.py`, `python evals/reviewer/test_reviewer.py`, `python scripts/test_export_demo_db.py`.
- The raw-scope tests in `agent/test_sandbox_lockdown.py` (6) and `agent/test_agent.py` (5) need the full `warehouse.duckdb`; against `demo/warehouse.duckdb` (marts only, `OLIST_DB_PATH`) those 11 tests fail by design.

## Rules that must not be broken
- The default analyst prompt hash (sha256 5b29b55d...4e68; full value in agent/test_agent.py) must stay unchanged. A test checks it.
- Tune on the dev split only. The hidden split needs `--confirm-hidden`. Never open or commit per-question hidden data: evals/runs/detail/, evals/reviewer/runs/detail/ and the reviewer held-out cases and key are gitignored. Only aggregates are committed.
- Write and commit the acceptance criteria before a hidden run (see evals/README.md and evals/reviewer/README.md).
- Gold SQL and answer keys never reach an agent. grader.py, test_grader.py, questions.yaml and evals/gold/ stay outside the analyst's sandbox. The reviewer reads only the four fields in `INPUT_FIELDS` (agent/reviewer.py); none is an answer key.
- Reviewer label corrections are recorded in the case's `label_history`, never silent. Summaries report both label sets.
- Do not push. Use branches and pull requests. Commit messages end with the Claude-Session line the session specifies. Never add Co-Authored-By.
- Never print or commit the API key.

## Source of truth
- docs/metrics.md: definitions, rules and validated numbers.
- docs/data_notes.md: facts and traps about the data.
- sql/validation/: queries that reproduce each validated number, with expected values in the header.
- evals/README.md, evals/reviewer/README.md: eval rules, metrics, acceptance criteria and recorded results.
- If a model disagrees with a validated number, the model is wrong until proven otherwise.

## Results and history
- Headline pipeline results and limitations: README.md ("Results").
- Run summaries (counts and rates only, committed): evals/runs/ (analyst and pipeline) and evals/reviewer/runs/. Each analyst summary records `earlier_hidden_runs`.
- Hidden analyst runs so far: 9 (6 before the three pipeline runs, plus those 3). The reviewer's held-out set has had one run and is burned for tuning.

## Conventions
- Layers: raw -> staging (1:1 views, no logic) -> intermediate (shared rules and grain reductions, never queried directly) -> marts (the only layer users and agents query).
- Every model has a "one row per ___" sentence in its description and a test that proves it.
- Test where the risk is introduced. Do not repeat tests already in an upstream layer. not_null only where a metric depends on the column.
- Composite keys use dbt_utils.generate_surrogate_key, with not_null on the component columns.
- Start from the grain table and left join. Reduce many-side tables (items, payments, reviews) to one row per order before joining. Never join two many-side tables.
- Document marts fully. Staging gets a model description and inline text only where a column has a trap. Before describing a column, search dbt/models for the column name. If it already has a description in another model, reuse it with doc(), creating the block (in the docs file of the first layer that documents it) if it is still inline. Shared blocks stay generic: no grain-specific numbers, no reporting rules (those live in metrics.md). Names in SQL, YAML, doc() and ref() must match exactly.
- One commit per unit of work, with its YAML, docs and tests. Merge commits, not squash.

## Decisions
- "Orders" means all orders placed. Revenue, delivery, review and customer metrics use delivered orders only. Shipped orders are not delivered.
- As-of date 2018-08-21 (dbt var as_of_date). Trend window Jan 2017 to Jul 2018. Never use the current date.
- Wide facts: status and customer location are copied onto the facts. Neither fact depends on the other: both read int_orders_enriched.
- int_orders_latest_reviews has one row per order that has a review. Orders without a review are absent, so left join it and keep a null score (never 0).
- dim_products holds the category rule: official translation, then a manual mapping for two names, then unknown.
- dim_customers is one row per person, delivered orders only, with no location because 39 people appear in several states. Repeat flags: overall (a delivered order on a later calendar day) and 180-day cohort (null when the first order is after 2018-02-22).
- Payments are out of scope for now. A future fct_order_payments is one row per payment.
- int_orders_enriched also holds the delivery columns (order_delivered_customer_date, order_estimated_delivery_date, delivery_days, is_late). fct_orders takes item totals from int_order_sellers (one row per order and seller) re-aggregated by order; item price and freight are null and item and seller counts 0 for orders without items.

## Facts (built)
- fct_orders: one row per order (99,441). No seller and no payments. Columns: order_id, customer_id, customer_unique_id, order_purchase_timestamp/day/week/month, order_delivered_customer_date, order_estimated_delivery_date, order_status, order_status_group, is_delivered, delivery_days and is_late (null unless delivered with a delivery date), customer_city, customer_state, items_count, sellers_count, order_price, order_freight_value, review_id, review_score.
- fct_order_items: one row per item line (112,650), key order_item_key. Order-level columns come from int_orders_enriched. Adds product_id, seller_id, product_category_name_en (from dim_products), seller_state (from stg_sellers), item_price, item_freight_value. No review score and no late flag (they would count once per item).
- fct_order_sellers: one row per order and seller (100,010), all statuses. Orders without items are absent. A multi-seller order counts once per seller, so count orders with count(distinct order_id); use fct_orders for order-level averages.
- Tie-outs: fct_orders reproduces 99,441 rows, 96,478 delivered, late rate 6.77% over 96,470 eligible orders, 95,832 delivered orders with a score averaging 4.156, average delivery time 12.5 days. fct_order_items has 112,650 rows. Delivered revenue is 13,221,498.11 in both, and the two must agree.

## Known limitations
- 12 questions per split: one question moves accuracy by 8.3 points, and there are no repeats or error bars.
- The hidden split has been reused (9 analyst runs): every further run is a weaker test, and there is no second held-out set.
- The withholding path (needs_human_review) was never triggered on the hidden set, so it is validated on dev only.
- The analyst reports an API error by class, status and type only, not its text; it should print the API error text.
- A run where the agent itself failed on some questions is saved as usual (graded format_error); it should be marked incomplete.

## Status
- Merged to main: dbt staging, intermediate and marts (dim_customers, dim_products, fct_orders, fct_order_items, fct_order_sellers), metric docs, the question set and grader (24 questions, 12 dev and 12 hidden), the analyst agent with its ablations, the reviewer (brief v2, one held-out run) and the pipeline (three hidden runs).
- Not built yet: the presenter and the dashboard.
