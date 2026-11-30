# olist-ai-analyst
AI analyst agents on the Olist e-commerce dataset: dbt + DuckDB + evals + insights generation

## Results

The same 12 hidden questions were run through three setups of the analyst -> reviewer
-> one-retry pipeline.

| Setup | First attempt correct | Shipped correct | Fixed by retry | Tool calls |
|---|---|---|---|---|
| marts, no docs, minimal brief | 6/12 | 11/12 (1 shipped wrong) | 5 | 74 |
| raw tables, no docs, minimal brief | 5/12 | 12/12 | 7 | 57 |
| marts, full docs, full brief | 12/12 | 12/12 | 0 | 19 |

### What this shows

- Context drives first-attempt accuracy. With docs and the full brief the analyst got
  all 12 right at the first attempt and needed about a quarter of the tool calls of the
  bare marts run (19 vs 74). Without them it got at most half right (6/12 and 5/12).
- The reviewer + retry loop is a safety net. In the two bare runs 13 first attempts were
  wrong; the loop fixed 12. It never turned a correct answer into a wrong one
  (broken_by_retry = 0 in all three runs). One confidently wrong answer was approved by
  the reviewer and shipped (marts, no docs).
- Cost: about $0.15-0.16 per question for the full pipeline at list prices, counting all
  tokens without cache discounts (upper bound). The reviewer is roughly a third of the cost.

### Limitations

- 12 questions per run: one question is 8 points, so 11/12 vs 12/12 is not a meaningful
  difference. No repeats, so no error bars.
- The hidden split was reused: the analyst has been run 9 times on it (6 before these
  three pipeline runs, plus these 3). Tuning was done on the dev split only and
  per-question hidden data was never read, and the pass criteria were committed before the
  runs (evals/README.md), but a reused set is a weaker test every time. No second
  held-out set has been run.
- The withholding path (needs_human_review) was never triggered on the hidden set, so it
  is validated on dev only.
- The reviewer shares its docs with the analyst and cannot query the warehouse, so it
  cannot catch errors the docs do not cover.
- Two of the three summaries record git_dirty=true; the working tree held only untracked
  run summaries, not code changes.

Raw summaries: `evals/runs/*_hidden_pipeline-hidden-*.json` (aggregates only).
