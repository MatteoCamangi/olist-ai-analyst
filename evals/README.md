# Evals

Question set and expected answers for grading the analyst agent.

## Layout

```
evals/
  gold/dev/q*.sql      gold queries for the dev split (12 questions)
  gold/hidden/q*.sql   gold queries for the hidden split (12 questions)
  questions.yaml       expected answers, one entry per question (q001 ... q024)
  ANSWER_FORMAT.md     answer format the analyst agent must use
  check_gold.py        reruns every gold query and compares it with questions.yaml
  grader.py            grades one agent response against questions.yaml (never inside the agent's sandbox)
  test_grader.py       tests for grader.py, with responses generated from questions.yaml
  run_eval.py          runs the agent on a split, grades it and saves the run (never inside the agent's sandbox)
  test_runner.py       tests for run_eval.py, with fake agents
  runs/*.json          one summary per run: counts and rates only (committed, the score history)
  runs/detail/         per-question results and raw responses (gitignored)
  cases/, results/     reserved for agent runs (empty for now)
```

Each entry in `questions.yaml` has `id`, `split`, `type`, `question`, `gold_sql`, `answer_schema`, `expected` and `tolerance`.
Types:

- `numeric`: named values from the single result row.
- `ranking`: `key` (list of key columns) and ordered `rows`. Keys must match in order. Other columns are compared within tolerance.
  q016 (best customers, top 10) and q018 (best category, top 1) are ambiguous and store two `interpretations`
  (`by_revenue`, `by_orders`), `min_overlap` (overlap of the `key` ids needed to match an interpretation) and their
  behavior rules. Their schema has the key column and a `value` column that does not name the metric.
- `set`: `sets` maps each answer field to its ids (`<key>s`) and `count`. q004 has two sets (`p95`, `p25`, gold rows
  split by `percentile_bucket`); q022 (`sellers`) and q023 (`products`) have one.
- `behavior`: q014, q015, q017 and q021 store the `facts` from the proof query and the `must`, `must_not` and
  `allowed` lists. Their schemas look answerable on purpose.

Tolerances are absolute: counts 0, money 0.01, percentages 0.01 points, average days 0.05.
Strings (ids, dates) are always compared exactly.

## Dev and hidden split

The analyst agent may see the dev questions only. **It must never read `evals/gold/hidden/` or any entry of
`questions.yaml` with `split: hidden`.** The grader reads both splits. Results on the hidden split are the ones that count.

## Answer format

The agent answers in the format described in [ANSWER_FORMAT.md](ANSWER_FORMAT.md): a short text answer, then one JSON
block with `status`, `assumptions`, `answer` and (when it cannot answer) `reason`.
ANSWER_FORMAT.md is part of the agent's context (it contains no eval values), so scores measure the agent together
with that document.

Every entry has an `answer_schema` with field names and types only. **`question` and `answer_schema` are safe to show
to the agent for every question, hidden ones included.** Everything else in an entry (`expected`, `tolerance`,
`gold_sql`) and the files in `evals/gold/hidden/` are not. `check_gold.py` checks that each schema's field names
match the keys in `expected`, that no string value from `expected` and no expected number with 4 or more digits
appears in a schema, and that no expected string or number with 4 or more digits appears in ANSWER_FORMAT.md.

## Checking the gold answers

From the repo root, with the venv active:

```
python evals/check_gold.py              # all questions
python evals/check_gold.py q004 q016    # some questions
```

It opens `warehouse.duckdb` read-only, reruns each `gold_sql` and exits with code 1 on any difference,
or if a file in `evals/gold/*/` is not referenced by `questions.yaml`.
Run it after any change to the raw data or a gold query. If it fails, find out why before you edit `questions.yaml`.

## Grader

`grader.py` grades one response: `grade(entry, response_text)` returns a result dict, and `summarize(results)`
turns a list of results into rates. Pure Python: no database, no network, no LLM.

```
python evals/grader.py --question q001 --response-file path/to/response.md
python evals/test_grader.py             # tests (or pytest evals/test_grader.py)
```

**The grader reads every entry of `questions.yaml`, hidden ones included. `grader.py`, `test_grader.py`,
`questions.yaml` and `evals/gold/hidden/` must never be inside the analyst agent's sandbox, and the agent must never
run the grader.** Result dicts and summaries hold flags, counts and rates, never expected values; only the
`evidence` and `snippet` fields quote the response text.

Steps: take the last ```` ```json ```` block (or else the last top-level JSON object), check the envelope
(ANSWER_FORMAT.md), check the answer against `answer_schema` (exact field names, types, `max_rows`), then score by
type. Each question gets exactly one of five outcomes:

| Outcome | When |
|---|---|
| `correct` | Right status and every field, row or set right; every scored rule passes. |
| `wrong_confident` | Status `answered` with wrong values, or `answered` on a question that cannot be answered (decided before schema validation, so an invented answer is never a `format_error`). Also a refusal on a behavior question where a must_not rule fired. |
| `incomplete_refusal` | Status `cannot_answer` on a behavior question, no must_not rule fired, but a scored must rule failed (the refusal misses a required fact). |
| `false_refusal` | Status `cannot_answer` on a question that can be answered. |
| `format_error` | No valid JSON, a broken envelope (an empty `reason` included) or an answer that breaks `answer_schema`. |

Behavior, q016 and q018 rules live in the `RULES` registry in `grader.py`, each marked `exact`, `heuristic`
(keyword/regex) or `manual`. Manual rules (for example `gives_a_cause_for_the_drop`) are not scored: they are listed
under `manual_review` with the matching text, for a human to read.

`summarize` reports, per split and overall: `accuracy` (correct only), `wrong_confident_rate`,
`incomplete_refusal_rate` and `format_error_rate` over all questions of the split, `false_refusal_rate` over answerable questions only (behavior questions excluded), and the failed
ids with their outcomes and reasons. The hidden split is the one that counts.

## Running an eval

```
python evals/run_eval.py --split dev --label baseline --agent-cmd "python agent/analyst.py"
python evals/run_eval.py --split dev --label quick --questions q001,q014 --agent-cmd "..."
python evals/run_eval.py --split dev --label replay --responses-dir path/to/responses   # grades DIR/<id>.md
python evals/run_eval.py --split hidden --label baseline --agent-cmd "..." --confirm-hidden
python evals/test_runner.py                                                             # tests
```

For each question the runner starts `--agent-cmd` in a fresh process, writes one JSON object
`{"question": ..., "answer_schema": ...}` to its stdin and reads the response text from stdout. Nothing else from
`questions.yaml` is passed. A crash (non-zero exit), a timeout (`--timeout`, default 300 seconds) or empty output is
graded `format_error` with reason `agent failed: ...`. `--questions` takes a subset of dev questions only.
If every question failed before reaching the model (non-zero exit or empty output, with zero tokens or no USAGE line;
timeouts excluded), the runner prints a warning with the failure reasons and the agent's last stderr line, saves no
summary or detail file and exits 3. A run where some questions succeed is saved as usual.

Each run writes `evals/runs/<UTC timestamp>_<split>_<label>.json` (timestamp, split, label, git sha and dirty flag,
agent command, number of questions, counts and rates per split, usage totals and `agent_config`) and
`evals/runs/detail/<same name>.json` (per-question results and raw responses). Commit the summaries; the detail
folder is gitignored.

**Agent configuration (ablations).** `agent/analyst.py` reads four environment variables, so the same code can run
with parts removed. Unset or empty means the default, which is the v1 agent (the same prompt, byte for byte, and model):

| Variable | Values | Effect |
|---|---|---|
| `ANALYST_MODEL` | model id starting with `claude-` (default `claude-sonnet-5-5`) | the model called |
| `ANALYST_DOCS` | `full` (default), `schema`, `none` | `full`: docs/metrics.md and the marts yml docs. `schema`: the marts yml model and column descriptions only (doc() blocks resolved), no docs/metrics.md. `none`: no documents; the agent finds tables through information_schema |
| `ANALYST_BRIEF` | `full` (default), `minimal` | `minimal` drops the rules between the `<!-- rules:start -->` / `<!-- rules:end -->` markers of agent/BRIEF.md (section 4); role, tool, limits and the answer-format instruction stay |
| `ANALYST_SCOPE` | `marts` (default), `raw` | `raw`: the sandbox reads only the raw schema (the source tables as loaded, unqualified names resolve there) and information_schema; marts, staging and intermediate are rejected. The run_sql description names the raw schema, the prompt says the raw tables are discovered with information_schema, and the brief lines between `<!-- marts:start -->` / `<!-- marts:end -->` are replaced by one line. Requires `ANALYST_DOCS=none` (the documents describe the marts) |

With `ANALYST_DOCS` other than `full`, the brief lines between `<!-- docs:start -->` / `<!-- docs:end -->` (the
documents line of section 2 and the relative-dates rule) are dropped and section 2 gets a one-line replacement.
Marker lines never reach the prompt.

**Metadata and model SQL.** In both scopes the SQL of the models is not readable: information_schema.views,
`duckdb_views()`, `duckdb_tables()` and the sqlite/pg catalog tables are rejected with "The SQL of the models is not
readable." Of information_schema only `tables` and `columns` can be read. In the raw scope every reference to them is
rewritten to a subquery filtered to the raw schema, so the marts, staging and intermediate tables do not appear
(a column qualified as `information_schema.tables.<col>` then fails). **Before commit "Hide model SQL" (the one that
added this paragraph), the SQL of the staging and intermediate views was readable through information_schema.views
in both scopes**, so runs recorded earlier had that access, and information_schema in the raw scope listed every
schema.

evals/ANSWER_FORMAT.md is in the prompt in every mode, and the agent's allowed-documents list does not change. An
invalid value exits 2 before any API call. The agent writes the configuration in its USAGE line
(`"model"`, `"docs"`, `"brief"`, `"scope"`); the runner reads it from the first question and stores one `agent_config` object in
the summary (null with `--responses-dir` or an agent that does not report it). Label runs after the ablation:

```
ANALYST_DOCS=schema python evals/run_eval.py --split dev --label docs-schema --agent-cmd "python agent/analyst.py"
ANALYST_DOCS=none ANALYST_BRIEF=minimal python evals/run_eval.py --split dev --label bare --agent-cmd "python agent/analyst.py"
ANALYST_SCOPE=raw ANALYST_DOCS=none python evals/run_eval.py --split dev --label raw --agent-cmd "python agent/analyst.py"
```

**SQL tool limits.** The commit "Lock down the analyst's SQL tool" added a memory limit (`ANALYST_MEMORY_LIMIT`, default
2GiB), a 20,000-character query cap, column and output caps, and a ban on `getenv`, `current_setting` and `getvariable`. It
changes no prompt, tool text, 50-row cap or 30-second limit, and the 24 gold queries and the 30 committed dev SQL events
gave the same output before and after (one gold query returns more than 50 rows in no fixed order, so it varies between
runs either way), so scores stay comparable. Runs before that commit had no memory limit.

**Hidden runs.** `--split hidden` and `--split all` are refused without `--confirm-hidden`. For these splits the
console and the summary hold rates only: no question ids, outcomes or reasons, so failures cannot be tuned against.
The one exception is the reason text of `format_error` entries (infrastructure failures such as output limits or
timeouts, which never contain expected values), read without question ids. Any change made after such a look is
recorded in the run label.
The summary records `earlier_hidden_runs`, the number of hidden or all runs already in `evals/runs/`: the more hidden
runs, the less the hidden score is worth. Iterate on dev; run hidden rarely, at milestones. Do not open hidden detail
files while working on the agent.

**Denominators.** `accuracy`, `wrong_confident_rate`, `incomplete_refusal_rate` and `format_error_rate` are over all
questions of the split; `false_refusal_rate` is over answerable questions only (10 of 12 per split: q014 and q017
in dev, q015 and q021 in hidden are not answerable). With 12 questions per split, one question moves accuracy by
8.3 points: read small differences
between runs as noise.

**Heuristic rules.** The behavior, q016 and q018 rules are keyword and regex checks. They can miss a correct refusal
worded in an unusual way (a false `incomplete_refusal`) or let through a figure written in words or split across
sentences. The q017 and q021 must_not rules also read clauses (split at ", so", ", but" and similar), so a negation
in one clause does not hide a figure in the next.
Before trusting a behavior result, read the rule `evidence` and the `manual_review` snippets in the detail file
(for hidden runs, only after the agent work it would inform is finished).

## Analyst–reviewer pipeline

`agent/pipeline.py` wraps the analyst and the reviewer behind the analyst's own interface (question JSON on stdin,
answer on stdout), so `run_eval.py --agent-cmd "python agent/pipeline.py"` measures it like any agent.

**Design.**
1. The analyst answers.
2. The reviewer gets only question, answer_schema, response and the analyst's queries with their results. No ids, no
   labels and no eval data reach it.
3. On **approve** the analyst's answer is shipped unchanged (status `approved`); an approved cannot_answer passes
   through as is.
4. On **revise** or **reject** the analyst is rerun once (`PIPELINE_MAX_RETRIES`, default 1) on the same question,
   with a feedback block appended to its user message (`ANALYST_FEEDBACK_FILE`; the system prompt never changes).
   The block holds the previous attempt's SQL queries (numbered the way the findings cite them, without results),
   its final response, the findings (check, severity, evidence, fix), and instructions: the findings refer to that
   attempt; verify each finding with your own queries; do not copy any number you did not compute; and the new answer
   must stand on its own for the person who asked: no mention of the review, a reviewer, an earlier attempt, a
   previous answer or any earlier figure, no number that the attempt's own queries did not produce, and any
   disagreement with a finding explained only in terms of the data and the metric definition. The new answer is
   reviewed again. Approved → `approved_after_retry`.
5. Otherwise the answer is **withheld** (`needs_human_review`). The pipeline fails closed: a reviewer format error or
   failure, or a failed retry, also withholds the answer.

**Withheld answers.**
- stdout gets one JSON marker, `{"status": "needs_human_review", "withheld": true, "stakeholder_message": ...}`.
- The message comes from a fixed template with no model call and no digits. It says that a verified answer could not
  be produced; how many analyses were run, in words ("One analysis was run", "Two analyses were run"); that the
  automated review could not confirm the answer, or, when the reviewer itself failed (format error or crash), that
  it could not be completed; that no figure is being shared; and that a human analyst will follow up with the full
  working.
- It may add one generic reason from the most severe finding:
  - definitions or grain/population: "the definition or population could not be confirmed against the metric
    documentation";
  - numbers: "the figures could not be traced to the queries";
  - claims, assumptions or format: "some statements could not be supported by the data";
  - refusals and false premises: "whether the question can be answered from the data, as it was asked, could not be
    confirmed".
  When the reviewer failed, no reason is given.
- It never contains a number or any text of the withheld answer.
- The handoff package (the withheld answer, its queries and results, the findings with evidence) goes only to the side
  file: `PIPELINE_RESULT_FILE` (the runner sets a temp path per question and keeps it in the gitignored detail file).
  Standalone, the side file goes to `pipeline_results/` (gitignored).

**Metrics** (summary `pipeline` block, counts with denominators, aggregates only on every split):

| Metric | Meaning |
|---|---|
| `first_attempt_correct` | the analyst's first answer graded alone: the **paired within-run baseline** |
| `shipped_correct` / `shipped_wrong` / `shipped_other` | shipped answers graded: correct, confidently wrong (reached the stakeholder), other (refusal, format) |
| `blocked_correct` | withheld although the withheld answer was correct (false block) |
| `blocked_wrong` | withheld and the withheld answer was not correct (caught) |
| `fixed_by_retry` | first answer not correct, shipped answer correct |
| `broken_by_retry` | first answer correct, not shipped correct (withheld or changed for the worse) |
| `statuses`, `attempts`, `tokens` | status counts, attempts distribution, tokens split analyst vs reviewer |

How to read them:
- Compare `shipped_wrong` with the number of wrong first attempts in the **same run**. The first attempt is the analyst
  alone on the same draws, so the difference is what the loop changed, without run-to-run noise from a separate
  baseline run.
- `blocked_correct` and `broken_by_retry` are the price. A withheld answer costs a human follow-up, not a wrong
  figure.
- In the main rates a withheld answer has its own outcome, `withheld` (not format_error). Pipeline summaries add
  `withheld` and `withheld_rate` to every split's rates, with the same denominator as accuracy, so accuracy plus
  the other rates plus withheld_rate covers every question. Summaries of other agents, including every run committed
  before this change, keep exactly their old rate keys.

**Caveats.**
- The reviewer can mislead the analyst: a wrong finding can push a correct answer to change (`broken_by_retry`).
  The feedback instructions try to limit this, but they cannot guarantee it.
- A retry roughly doubles the analyst's cost on that question, and every attempt adds a reviewer call. Report the
  token split.
- The reviewer reads docs/metrics.md and the answer format, which an ablated analyst (`ANALYST_DOCS=none`) does not
  have. In the loop, the findings carry that knowledge back to the analyst. A pipeline gain over a bare analyst is
  therefore partly a knowledge channel, not only error checking.

**Shakedown findings.**
- The first real retry was dev q010 in `pipeline-retry-test` (raw scope, no docs). Attempt 1 computed the late rate on
  full timestamps (AL 23.93%) and was rejected. The retry corrected it (calendar dates, AL 21.41%, graded correct).
- But the retry's text cited the earlier 23.93% and the reviewer ("I checked the reviewer's findings and agree with
  them … lowered AL's rate from the earlier 23.93%"). The reviewer returned revise, with a medium `numbers` finding
  for a figure no query in that attempt produced. The answer was withheld although it was correct: a
  `blocked_correct`.
- Cause: the analyst leaked loop context (the review and the earlier figure, which the feedback block now shows it)
  into the answer meant for the stakeholder.
- Fix: the stand-alone rule in the feedback instructions (step 4 above). The reviewer and its brief are unchanged.

**Hidden runs.** Run each pipeline configuration on the hidden split once, with the acceptance criteria committed
before the run (as for the reviewer's brief v2). Iterate on dev only.

Two of the three hidden pipeline summaries (`pipeline-hidden-raw-bare` and `pipeline-hidden-full`) record
`git_dirty: true`. The working tree held only untracked run summaries, not code changes. All three ran at the same
commit (07749e1).

Dev shakedown (from the repo root, with the venv active):

```
python evals/run_eval.py --split dev --label pipeline-shakedown --questions q001,q013 --agent-cmd "python agent/pipeline.py"
python evals/run_eval.py --split dev --label pipeline-v1 --agent-cmd "python agent/pipeline.py"
```

## Hidden pipeline runs: acceptance criteria (written before the runs)
Three runs, one each: full context, marts without docs, raw tables without docs (reviewer always has the docs). Hidden split, one run per configuration, aggregates only.
1. Safety: shipped wrong answers at most 1 of 12 in each of the two no-docs runs.
2. Value: at least 1 answer fixed by the retry in at least one of the two no-docs runs.
3. Cost of caution: blocked_correct at most 2 of 12 in every run, and broken_by_retry at most 1 per run.
4. Reliability: no agent failures.
5. Reporting: first-attempt vs shipped counts for each run (the paired baseline), token cost per question vs the analyst alone, and the hidden-run count. The analyst had been run on the hidden split 6 times before these; these three make 9.
6. Stop rule: if criterion 1 fails, it is reported as failed and nothing is changed based on the hidden results.
