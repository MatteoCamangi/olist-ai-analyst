# olist-ai-analyst

This repo is an AI data analyst for the Olist dataset, about 100,000 orders from a Brazilian online marketplace. You ask it a business question in plain English, like which state has the highest rate of late deliveries, or how revenue splits across product categories. It writes the SQL, runs it on a DuckDB database whose tables were built and tested with dbt, and answers with the number, the assumptions behind it and the definition of the metric it used.

**Try it live:** [olist-ai-analyst-demo.streamlit.app](https://olist-ai-analyst-demo.streamlit.app)
(saved answers are instant; a few live questions are available each day).

If the data can't answer the question, or the question rests on something that isn't true, it says so instead of guessing.

A second agent, the reviewer, reads each answer next to the SQL it ran, the results and the metric definitions. If something looks off, it sends the answer back for one retry. If the answer still isn't right, it is held back for a human to look at instead of being sent to whoever asked.

Everything is measured. Code grades each answer against reference SQL, tuning happens on one set of questions, and the final checks use a separate hidden set whose answers the analyst never sees. A summary of every graded run is kept in the repo, including the ones that went badly. The sample is small (12 questions per run), so the numbers below show a direction rather than a proof.

How the questions and grading work is in [evals/README.md](evals/README.md), and how the reviewer is tested is in [evals/reviewer/README.md](evals/reviewer/README.md).

## Results

The same 12 hidden questions were run through three setups of the analyst -> reviewer
-> one-retry pipeline.

| Setup | First attempt correct | Shipped correct | Fixed by retry | Tool calls |
|---|---|---|---|---|
| marts, no docs, minimal brief | 6/12 | 11/12 (1 shipped wrong) | 5 | 74 |
| raw tables, no docs, minimal brief | 5/12 | 12/12 | 7 | 57 |
| marts, full docs, full brief | 12/12 | 12/12 | 0 | 19 |

Marts are the cleaned, tested tables; raw tables are the unprocessed source tables; docs are the written metric definitions and table descriptions; the brief is the analyst's written instructions; hidden questions are the held-back set, meant to stay out of tuning (see Limitations).

### What this shows

- First-attempt accuracy was highest with full docs and the full brief. Docs and brief
  changed together, with one run per setup and 12 questions, so their effects cannot be
  separated.
- In the two no-docs runs the retry loop fixed 12 of 13 wrong first attempts, partly
  because the reviewer had docs the analyst lacked. One wrong answer still shipped. Across
  all three runs two already-correct answers were sent to retry (one raw-bare, one full)
  and ended correct. The loop never broke a correct answer, though a dev shakedown once
  withheld one (cause fixed; see "Shakedown findings" in [evals/README.md](evals/README.md)).
- About $0.15-0.16 per question at list prices as of 2026-11-03 (upper bound, no cache
  discounts); the reviewer is 26-44% of the cost.

### Limitations

- Tiny sample and no repeats: one question is 8 points and there are no error bars, so
  one-question differences are noise.
- The hidden split was reused (9 analyst runs). The agent changed between the early hidden
  runs, and this README cannot say what informed those changes. The reason text of
  format_error entries was read without question ids (see "Hidden runs" in
  [evals/README.md](evals/README.md)). There is no second held-out set, so every further
  run is a weaker test.
- The reviewer cannot query the warehouse, so it cannot catch errors the docs do not
  cover, and it can mislead the analyst: a wrong finding can push a correct answer to
  change (see the pipeline caveats in [evals/README.md](evals/README.md)).
- The withholding path (needs_human_review) was never triggered on the hidden set, so it
  is validated on dev only.

Raw summaries: `evals/runs/*_hidden_pipeline-hidden-*.json` (aggregates only).

## Quick start

The Olist CSVs ("Brazilian E-Commerce Public Dataset by Olist", on Kaggle) are not in the repo; download them into `data/raw/` first.

```
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
python load_raw.py                            # loads the CSVs into warehouse.duckdb (first time only)
cd dbt && dbt deps && dbt build && cd ..      # build and test the warehouse
python evals/check_gold.py                    # reference SQL still matches
python agent/test_agent.py && python agent/test_pipeline.py    # tests, no API calls
python evals/run_eval.py --split dev --label <label> --agent-cmd "python agent/pipeline.py"   # calls the API
```
Agents read the key from the `OLIST_AGENT_API_KEY` environment variable. More commands and rules: CLAUDE.md.

Live demo (needs the key): `streamlit run app/ask.py`. The default public mode shows saved examples from `demos/` and limits live questions.
The answer comes first (headline, an optional bar or line chart drawn from the analyst's own query results), with the details, the metric definition, the SQL and how the answer was checked in collapsed sections. Amounts are shown in Brazilian reais (R$). The dataset's field descriptions do not name a currency; this follows from it being Brazilian marketplace data.
Owner mode, with no limits and a button to save examples: `DEMO_MODE=owner streamlit run app/ask.py`.
Public mode allows `DEMO_DAILY_CAP` live questions a day for everyone (default 10).
A hosted copy sets `OLIST_DB_PATH=demo/warehouse.duckdb`, a marts-only database (about 30 MB) made by `python scripts/export_demo_db.py`; rerun it after every `dbt build`.

Data: the [Brazilian E-Commerce Public Dataset by Olist](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce),
licensed under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/).
`demo/warehouse.duckdb` is a transformed copy (modelled with dbt, marts only) and is shared
under the same licence, for non-commercial use. This project is not affiliated with or
endorsed by Olist.
