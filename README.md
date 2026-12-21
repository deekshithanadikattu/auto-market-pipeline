# Auto Industry Market Data Pipeline

[![ci](https://github.com/deekshithanadikattu/auto-market-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/deekshithanadikattu/auto-market-pipeline/actions/workflows/ci.yml) [![daily-pipeline](https://github.com/deekshithanadikattu/auto-market-pipeline/actions/workflows/pipeline.yml/badge.svg)](https://github.com/deekshithanadikattu/auto-market-pipeline/actions/workflows/pipeline.yml)

An automated ELT pipeline that pulls daily stock prices for 9 automotive companies (India, Japan, US listings), loads them into a DuckDB warehouse, models them with dbt into a tested star schema, runs itself every weekday on GitHub Actions, and serves a live Streamlit dashboard.

**Live dashboard:** [auto-market-pipeline.streamlit.app](https://auto-market-pipeline-nadikattu.streamlit.app/)

![Dashboard](docs/dashboard.png)



## Architecture

```
yfinance API ──► Python extract ──► DuckDB  raw.prices
                                        │
                                   dbt build
                     staging.stg_prices  →  analytics.dim_company
                                         →  analytics.fct_daily_prices
                                         →  analytics.mart_monthly_performance
                                        │
                                Streamlit dashboard

GitHub Actions: daily-pipeline runs extract + dbt every weekday (scheduled 22:00 UTC)
                ci runs pytest + dbt build/tests on every push and pull request
```
![Architecture](docs/architecture.png)

## Tech stack

| Tool | Role | Why | Production equivalent |
|---|---|---|---|
| Python + yfinance | Extract & load | Free daily market data, no API key | Fivetran / Airbyte, any REST API |
| DuckDB | Warehouse | Real analytical SQL in a single file | Snowflake, BigQuery |
| dbt (dbt-duckdb) | Transform & test | Layered models, tests, lineage | Same tool |
| GitHub Actions | Scheduling + CI | Free cloud cron; tests on every push | Airflow, Dagster; Jenkins, GitLab CI |
| Streamlit + Plotly | Dashboard | Python-only, free hosting | Tableau, Looker |

## Companies tracked

Maruti Suzuki, Mahindra & Mahindra, TVS Motor, Bajaj Auto, Hero MotoCorp, Eicher Motors (NSE); Toyota, Honda (NYSE ADRs); Suzuki Motor Corp (Tokyo). The list lives in `dbt_project/seeds/companies.csv`, which is the single source of truth for both the extract script and the dimension table.

## Data model (star schema)

![dbt lineage](docs/lineage.png)

| Model | Layer | Grain | Notes |
|---|---|---|---|
| `stg_prices` | staging (view) | ticker × trading day | renamed, typed, null closes dropped, deduplicated |
| `dim_company` | mart | ticker | name, country, segment, currency |
| `fct_daily_prices` | mart (fact) | ticker × trading day | daily return (`LAG`), 20-day moving average, 52-week high |
| `mart_monthly_performance` | mart | ticker × month | monthly return, average volume, volatility |

## Data quality (18 dbt tests)

| Test | Catches |
|---|---|
| `unique` + `not_null` on `price_id`, `month_id`, `dim_company.ticker` | duplicate or missing rows |
| `not_null` on ticker, date, close | broken extracts |
| `positive_value` (custom generic test) on close | corrupt prices |
| `accepted_values` on segment | typos in the seed |
| `relationships` fact → dim_company | tickers loaded without company metadata |
| `assert_high_not_below_low` (singular test) | impossible OHLC rows |

`dbt build` runs tests right after each model, so a failing staging test **skips every downstream model** and bad data never reaches the dashboard.

## Run it locally

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python run_pipeline.py                # extract + dbt build
streamlit run dashboard/app.py        # open http://localhost:8501
```

Unit tests for the extract step (no network needed): `pytest -q`

## CI/CD

- **CI** ([ci.yml](.github/workflows/ci.yml)): every push and pull request runs the pytest unit tests, then `dbt build` on a scratch copy of the warehouse, which rebuilds every model from raw data and runs all 18 data tests. A broken model or failing test marks the commit red.
- **CD**: Streamlit Community Cloud redeploys the dashboard on every push to `main`, and the scheduled [pipeline.yml](.github/workflows/pipeline.yml) job extracts new prices every weekday, runs `dbt build`, and commits the refreshed warehouse, which the dashboard picks up.

## Design decisions

- **ELT, not ETL.** Raw data lands untouched; all transformation happens in SQL inside the warehouse, so models can be rebuilt from raw at any time.
- **Idempotent loads.** `PRIMARY KEY (ticker, date)` + `INSERT OR REPLACE`. Running the pipeline twice gives the same row count.
- **Incremental with a 7-day overlap.** New tickers are backfilled 2 years; existing tickers re-pull from (last loaded date − 7 days). The overlap absorbs late corrections, and anchoring on the last loaded date fills gaps after missed runs.
- **Fault isolation.** Each ticker retries 3× with backoff; one failure doesn't stop the others. If all fail, the job exits non-zero and GitHub marks the run failed.
- **Source isolated in one file.** Switching to Alpha Vantage or Stooq only changes `extract_prices.py`.
- **Prices are in local currency** (INR/USD/JPY), so cross-company comparisons use returns and indexed performance, not raw prices.

### Known trade-off
For v1 the DuckDB file is committed back to the repo by the scheduled job. That's fine at this size, but in production state would live in object storage (S3) or a cloud warehouse, with secrets in a secrets manager.

## AI data quality agent

`agent/` adds an AI agent (Gemini API, tool calling) that checks whether dashboard numbers can be trusted. It recalculates each metric from raw prices, then chooses its own follow-up checks, including read-only SQL, until it can name a root cause and write a report.

**Evaluation** (`python -m agent.evaluate`): 12 cases built by breaking copies of the warehouse on purpose.

| Result | Score |
|---|---|
| Broken cases the 18 dbt tests missed | 8 of 9 |
| Broken cases the agent flagged | 9 of 9 |
| Broken cases with the correct root cause | 9 of 9 |
| False alarms on clean data | 0 of 3 |

A full scan of 234 company-months also found 13 zero-volume placeholder rows in the real data that the dbt tests did not catch.

Run it: `pip install -r requirements-agent.txt`, set `GEMINI_API_KEY`, then `python -m agent.agent --scan --limit 3`.

## Next steps

- Orchestrate with Airflow/Dagster, with alerting on failure
- Move storage to S3 + Snowflake/BigQuery
- Incremental dbt models (`materialized='incremental'`)
- Source freshness checks and Slack alerts
- An LLM "ask your data" text-to-SQL feature over the marts

---
Data from Yahoo Finance via yfinance, for educational use only.

Built by **Deekshitha Reddy Nadikattu** · [LinkedIn](https://www.linkedin.com/in/deekshitha-reddy-nadikattu-ba1b17290/)
