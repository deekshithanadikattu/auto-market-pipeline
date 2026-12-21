"""
The agent's tools: plain Python + SQL checks. No AI in this file.

Every function opens the warehouse READ-ONLY and returns a small dictionary,
so the agent can look at the data but can never change it.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "warehouse.duckdb"
MAX_ROWS = 30            # never send the model a huge table
BIG_MOVE = 0.25          # a one-day price move above 25% is suspicious
TOLERANCE = 1e-6         # ignore tiny rounding differences


def _query(db_path, sql: str, params=None) -> list[dict]:
    """Run one read-only query and return rows as dictionaries."""
    con = duckdb.connect(str(db_path), read_only=True, config={"enable_external_access": "false"})
    try:
        cur = con.execute(sql, params or [])
        names = [col[0] for col in cur.description]
        rows = cur.fetchmany(MAX_ROWS)
    finally:
        con.close()
    return [{n: _clean(v) for n, v in zip(names, row)} for row in rows]


def _clean(value):
    """Dates and decimals are not valid JSON, so convert them."""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _month_start(month: str) -> str:
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise ValueError("month must look like 2026-11")
    return month + "-01"


# Recalculates the monthly numbers straight from raw.prices, without using any
# dbt model. If this and the dashboard table disagree, something broke between.
RECALC_SQL = """
with prices as (
    select trim(ticker) as ticker, date, close, volume,
           close / lag(close) over (partition by ticker order by date) - 1 as daily_return
    from raw.prices
    where close is not null
),
monthly as (
    select ticker,
           cast(date_trunc('month', date) as date) as month_start,
           arg_max(close, date)      as month_close,
           avg(volume)               as avg_volume,
           stddev_samp(daily_return) as volatility,
           count(*)                  as trading_days
    from prices
    group by 1, 2
)
select *,
       month_close / lag(month_close) over (partition by ticker order by month_start) - 1
           as monthly_return
from monthly
"""
METRICS = ["month_close", "monthly_return", "avg_volume", "volatility", "trading_days"]


def _same(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= TOLERANCE * max(1.0, abs(a), abs(b))


# ---------------------------------------------------------------- tool 1
def compare_dashboard_to_raw(db_path, ticker: str, month: str) -> dict:
    """Dashboard numbers vs the same numbers recalculated from raw prices."""
    start = _month_start(month)
    cols = ", ".join(METRICS)
    dash = _query(db_path, f"select {cols} from analytics.mart_monthly_performance "
                           "where ticker = ? and month_start = cast(? as date)", [ticker, start])
    raw = _query(db_path, f"select {cols} from ({RECALC_SQL}) "
                          "where ticker = ? and month_start = cast(? as date)", [ticker, start])
    if not dash or not raw:
        return {"error": "No data for that ticker and month",
                "in_dashboard": bool(dash), "in_raw": bool(raw)}
    metrics = {m: {"dashboard": dash[0][m], "recalculated": raw[0][m],
                   "match": _same(dash[0][m], raw[0][m])} for m in METRICS}
    return {"metrics": metrics, "mismatched": [m for m in METRICS if not metrics[m]["match"]]}


# ---------------------------------------------------------------- tool 2
def compare_daily_rows(db_path, ticker: str, month: str) -> dict:
    """Row-by-row: raw prices vs the daily table the dashboard is built from."""
    start = _month_start(month)
    where = "ticker = ? and date_trunc('month', {d}) = cast(? as date)"
    missing = _query(db_path, f"""
        select date from raw.prices where {where.format(d='date')} and close is not null
        and date not in (select trade_date from analytics.fct_daily_prices where ticker = ?)
        order by 1""", [ticker, start, ticker])
    duplicated = _query(db_path, f"""
        select trade_date, count(*) as copies from analytics.fct_daily_prices
        where {where.format(d='trade_date')} group by 1 having count(*) > 1 order by 1""",
                        [ticker, start])
    different = _query(db_path, f"""
        select distinct r.date, r.close as raw_close, f.close_price as table_close,
               r.ingested_at as raw_loaded_at, f.ingested_at as table_loaded_at,
               r.ingested_at > f.ingested_at as raw_is_newer
        from raw.prices r join analytics.fct_daily_prices f
          on f.ticker = r.ticker and f.trade_date = r.date
        where r.ticker = ? and date_trunc('month', r.date) = cast(? as date)
          and abs(r.close - f.close_price) > 1e-6 * r.close
        order by 1""", [ticker, start])
    return {"dates_missing_from_daily_table": [r["date"] for r in missing],
            "dates_duplicated_in_daily_table": duplicated,
            "dates_with_different_close": different}


# ---------------------------------------------------------------- tool 3
def check_missing_days(db_path, ticker: str, month: str) -> dict:
    """Days when other companies on the same exchange traded but this one has no raw row."""
    suffix = ticker.split(".")[-1] if "." in ticker else ""
    same_exchange = "ticker like '%.' || ?" if suffix else "not contains(ticker, '.') and ? = ''"
    start = _month_start(month)
    peers = _query(db_path, f"select distinct ticker from raw.prices "
                            f"where {same_exchange} and ticker <> ?", [suffix, ticker])
    if not peers:
        return {"note": "No other company on this exchange, so missing days cannot be checked."}
    missing = _query(db_path, f"""
        select distinct date from raw.prices
        where {same_exchange} and ticker <> ?
          and date_trunc('month', date) = cast(? as date)
          and date not in (select date from raw.prices where ticker = ?)
        order by 1""", [suffix, ticker, start, ticker])
    return {"compared_with": [p["ticker"] for p in peers],
            "dates_missing_from_raw": [r["date"] for r in missing]}


# ---------------------------------------------------------------- tool 4
def check_raw_prices(db_path, ticker: str, month: str) -> dict:
    """Look for impossible or suspicious values in the raw prices."""
    rows = _query(db_path, """
        with p as (
            select date, open, high, low, close, volume,
                   close / lag(close) over (order by date) - 1 as daily_return
            from raw.prices where ticker = ?
        )
        select *,
               close <= 0                                         as not_positive,
               close > high * 1.0001 or close < low * 0.9999      as close_outside_high_low,
               abs(daily_return) > ?                              as big_move,
               volume = 0 and open = close and high = low         as placeholder_row
        from p where date_trunc('month', date) = cast(? as date)
        order by date""", [ticker, BIG_MOVE, _month_start(month)])
    flags = ["not_positive", "close_outside_high_low", "big_move", "placeholder_row"]
    bad = []
    for r in rows:
        problems = [f for f in flags if r[f]]
        if problems:
            bad.append({k: r[k] for k in ("date", "open", "high", "low", "close", "volume",
                                          "daily_return")} | {"problems": problems})
    return {"days_checked": len(rows), "suspicious_rows": bad}


# ---------------------------------------------------------------- tool 5
def run_sql(db_path, query: str) -> dict:
    """Let the agent ask its own question. One SELECT only, read-only."""
    q = query.strip().rstrip(";")
    if ";" in q or not re.match(r"(?is)^(select|with)\b", q):
        return {"error": "Only one SELECT query is allowed."}
    return {"rows": _query(db_path, q), "max_rows_returned": MAX_ROWS}


# ---------------------------------------------------------------- scan (no AI)
def scan(db_path) -> list[dict]:
    """Check every company and month in one go. Returns the ones worth investigating."""
    pairs = _all_pairs(db_path)
    flagged = []
    for ticker, month in pairs:
        reasons = []
        cmp = compare_dashboard_to_raw(db_path, ticker, month)
        if cmp.get("error") or cmp.get("mismatched"):
            reasons.append("dashboard differs from raw")
        if check_missing_days(db_path, ticker, month).get("dates_missing_from_raw"):
            reasons.append("missing raw days")
        if check_raw_prices(db_path, ticker, month)["suspicious_rows"]:
            reasons.append("suspicious raw prices")
        if reasons:
            flagged.append({"ticker": ticker, "month": month, "reasons": reasons})
    return flagged


def _all_pairs(db_path) -> list[tuple[str, str]]:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        # union: a month that vanished from one side must still be checked
        return con.execute("""
            select ticker, strftime(date, '%Y-%m') from raw.prices
            union
            select ticker, strftime(month_start, '%Y-%m') from analytics.mart_monthly_performance
            order by 1, 2""").fetchall()
    finally:
        con.close()


if __name__ == "__main__":
    hits = scan(DB_PATH)
    print(f"Checked {len(_all_pairs(DB_PATH))} company-months, flagged {len(hits)}")
    for h in hits:
        print(f"  {h['ticker']:<15}{h['month']}  {', '.join(h['reasons'])}")
