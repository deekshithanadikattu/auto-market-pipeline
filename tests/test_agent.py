"""Tests for the agent. No API key or network needed: the AI is replaced by a script."""
import sys
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent import checks                          # noqa: E402
from agent.agent import MAX_STEPS, investigate    # noqa: E402


@pytest.fixture
def db(tmp_path):
    """A tiny warehouse: tickers AAA and BBB, 4 trading days."""
    path = tmp_path / "test.duckdb"
    con = duckdb.connect(str(path))
    con.execute("""
        create schema raw; create schema analytics;
        create table raw.prices as
        select t.ticker, d.date::date as date, d.p as open, d.p + 1 as high, d.p - 1 as low,
               d.p as close, 1000::bigint as volume, timestamp '2026-01-10' as ingested_at
        from (values ('AAA'), ('BBB')) t(ticker),
             (values ('2025-12-31', 100.0::double), ('2026-01-05', 101.0::double),
                     ('2026-01-06', 102.0::double), ('2026-01-07', 110.0::double)) d(date, p);
        create table analytics.fct_daily_prices as
        select ticker, date as trade_date, close as close_price, volume, ingested_at from raw.prices;
    """)
    con.execute(f"create table analytics.mart_monthly_performance as {checks.RECALC_SQL}")
    con.close()
    return path


def change(path, sql):
    con = duckdb.connect(str(path))
    con.execute(sql)
    con.close()


def test_recalculation_is_correct(db):
    r = checks.compare_dashboard_to_raw(db, "AAA", "2026-01")
    assert r["mismatched"] == []
    assert r["metrics"]["monthly_return"]["recalculated"] == pytest.approx(0.10)
    assert r["metrics"]["trading_days"]["recalculated"] == 3


def test_finds_wrong_dashboard_number(db):
    change(db, "update analytics.mart_monthly_performance set monthly_return = 0.5 "
               "where ticker = 'AAA' and month_start = '2026-01-01'")
    assert checks.compare_dashboard_to_raw(db, "AAA", "2026-01")["mismatched"] == ["monthly_return"]


def test_finds_missing_day(db):
    change(db, "delete from raw.prices where ticker = 'AAA' and date = '2026-01-06'")
    assert checks.check_missing_days(db, "AAA", "2026-01")["dates_missing_from_raw"] == ["2026-01-06"]


def test_finds_bad_price(db):
    change(db, "update raw.prices set close = close * 10 where ticker = 'AAA' and date = '2026-01-06'")
    first = checks.check_raw_prices(db, "AAA", "2026-01")["suspicious_rows"][0]
    assert first["date"] == "2026-01-06"
    assert "close_outside_high_low" in first["problems"]


@pytest.mark.parametrize("query", ["drop table raw.prices", "select 1; drop table raw.prices",
                                   "delete from raw.prices"])
def test_agent_cannot_change_data(db, query):
    assert "error" in checks.run_sql(db, query)


class ScriptedChat:
    """Stands in for Gemini: plays back a fixed list of tool calls."""

    def __init__(self, script):
        self.script, self.results = list(script), []

    def send_text(self, text):
        return "", [self.script.pop(0)]

    def send_results(self, results):
        self.results += results
        return "", [self.script.pop(0)]


def call(name, **args):
    return {"id": "1", "name": name, "args": args}


def test_agent_loop_runs_tools_and_returns_report(db):
    chat = ScriptedChat([
        call("compare_dashboard_to_raw", ticker="AAA", month="2026-01"),
        call("made_up_tool"),
        call("submit_report", cause="no_issue", affected_dates=[], explanation="ok", suggested_fix="none"),
    ])
    report = investigate("AAA", "2026-01", db_path=db, chat=chat, verbose=False)
    assert report["cause"] == "no_issue"
    assert chat.results[0][1]["mismatched"] == []
    assert "error" in chat.results[1][1]          # a bad tool name must not crash the agent


def test_agent_stops_after_max_steps(db):
    chat = ScriptedChat([call("check_raw_prices", ticker="AAA", month="2026-01")] * (MAX_STEPS + 1))
    assert investigate("AAA", "2026-01", db_path=db, chat=chat, verbose=False)["cause"] == "gave_up"
