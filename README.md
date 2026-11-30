# olist-ai-analyst
AI analyst agents on the Olist e-commerce dataset: dbt + DuckDB + evals. Planned: insights generation, presenter and dashboard.

## Results

The same 12 hidden questions were run through three setups of the analyst -> reviewer
-> one-retry pipeline.

| Setup | First attempt correct | Shipped correct | Fixed by retry | Tool calls |
|---|---|---|---|---|
| marts, no docs, minimal brief | 6/12 | 11/12 (1 shipped wrong) | 5 | 74 |
| raw tables, no docs, minimal brief | 5/12 | 12/12 | 7 | 57 |
| marts, full docs, full brief | 12/12 | 12/12 | 0 | 19 |

### What this shows

- First-attempt accuracy was highest with full docs and the full brief: all 12 right, with
  about a quarter of the tool calls of the bare marts run (19 vs 74). The two no-docs runs
  got at most half right (6/12 and 5/12). Docs and brief changed together, with one run per
  setup and 12 questions, so their effects cannot be separated.
- The reviewer + retry loop is a safety net. In the two bare runs 13 first attempts were
  wrong; the loop fixed 12. In these three runs it never turned a correct answer into a
  wrong one (broken_by_retry = 0). One confidently wrong answer was approved by the
  reviewer and shipped (marts, no docs).
- Cost of caution: the reviewer sent an already-correct first attempt to retry once in
  raw-bare (8 retried, 7 fixed) and once in the full run (1 retried, 0 fixed); all ended
  correct. In a dev shakedown the pipeline withheld a correct answer (cause fixed; see
  "Shakedown findings" in [evals/README.md](evals/README.md)).
- Cost: about $0.15-0.16 per question for the full pipeline at list prices
  (claude-sonnet-5-5, $2 / $10 per million input / output tokens, as of 2026-11-03; they may
  have changed), counting all tokens without cache discounts (upper bound). The reviewer is
  26-44% of the cost depending on the run (35.5% overall).

### Limitations

- 12 questions per run: one question is 8 points, so 11/12 vs 12/12 is not a meaningful
  difference. No repeats, so no error bars.
- The hidden split was reused: the analyst has been run 9 times on it (6 before these
  three pipeline runs, plus these 3). The agent changed between the early hidden runs
  (labels such as v2-maxtokens, v3-harder, abl-floor), and this README cannot verify what
  informed those changes. Hidden summaries hold aggregates only; the one exception is the
  reason text of format_error entries, read without question ids, and any change made after
  such a look is recorded in the run label (see "Hidden runs" in
  [evals/README.md](evals/README.md)). The pass criteria for the three pipeline runs were
  committed before the runs, but a reused set is a weaker test every time. No second
  held-out set has been run.
- The withholding path (needs_human_review) was never triggered on the hidden set, so it
  is validated on dev only.
- The reviewer always has the docs. In the full-docs run the analyst had them too; in the
  two no-docs runs it did not, so part of the gain comes from the reviewer passing
  documentation knowledge back through its findings. The reviewer cannot query the
  warehouse, so it cannot catch errors the docs do not cover, and it can mislead the
  analyst: a wrong finding can push a correct answer to change (see the pipeline caveats in
  [evals/README.md](evals/README.md)).
- Two of the three summaries record git_dirty=true; the working tree held only untracked
  run summaries, not code changes.

Raw summaries: `evals/runs/*_hidden_pipeline-hidden-*.json` (aggregates only).
