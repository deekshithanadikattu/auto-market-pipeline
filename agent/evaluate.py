"""
Break the data on purpose, then see if the agent works out what happened.

Each scenario starts from a fresh COPY of the warehouse. Your real data is never touched.

Prepare the broken copies (no AI, no key):  python -m agent.evaluate --prepare
Run the agent on all of them:               python -m agent.evaluate
Run just some of them:                      python -m agent.evaluate --only stale_price clean_toyota
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess

import duckdb

from agent import checks
from agent.agent import investigate

EVAL_DIR = checks.ROOT / "agent_eval"
RESULTS = EVAL_DIR / "results.json"
FACT, MART = "analytics.fct_daily_prices", "analytics.mart_monthly_performance"


# ---- ways to break the data. {t}=ticker {m}=month start {mid}=a middle day {last}=last day
# rebuild=True  : raw data is broken, then dbt runs as normal (the bad data flows downstream)
# rebuild=False : something breaks after dbt has already run
SCENARIOS = {
    "clean_toyota":   dict(ticker="TM", cause="no_issue", sql=[], rebuild=False),
    "clean_maruti":   dict(ticker="MARUTI.NS", cause="no_issue", sql=[], rebuild=False),
    "clean_honda":    dict(ticker="HMC", cause="no_issue", sql=[], rebuild=False),
    "lost_raw_day":   dict(ticker="HMC", cause="missing_raw_days", rebuild=True, sql=[
        "delete from raw.prices where ticker='{t}' and date='{mid}'"]),
    "lost_month_end": dict(ticker="TVSMOTOR.NS", cause="missing_raw_days", rebuild=True, sql=[
        "delete from raw.prices where ticker='{t}' and date='{last}'"]),
    "price_times_10": dict(ticker="TM", cause="bad_raw_price", rebuild=True, sql=[
        "update raw.prices set close=close*10 where ticker='{t}' and date='{mid}'"]),
    "price_divided":  dict(ticker="BAJAJ-AUTO.NS", cause="bad_raw_price", rebuild=True, sql=[
        "update raw.prices set open=open/10, high=high/10, low=low/10, close=close/10 "
        "where ticker='{t}' and date='{mid}'"]),
    "fake_trading_day": dict(ticker="M&M.NS", cause="placeholder_rows", rebuild=True, sql=[
        "update raw.prices set open=close, high=close, low=close, volume=0 "
        "where ticker='{t}' and date='{mid}'"]),
    "stale_price":    dict(ticker="HEROMOTOCO.NS", cause="stale_dashboard", rebuild=False, sql=[
        "update raw.prices set close=close*0.97, low=least(low, close*0.97), "
        "ingested_at=ingested_at + interval 1 day where ticker='{t}' and date='{last}'"]),
    "lost_daily_row": dict(ticker="EICHERMOT.NS", cause="missing_daily_rows", rebuild=False, sql=[
        f"delete from {FACT} where ticker='{{t}}' and trade_date='{{mid}}'",
        f"update {MART} set trading_days=trading_days-1 where ticker='{{t}}' and month_start='{{m}}'"]),
    "doubled_row":    dict(ticker="MARUTI.NS", cause="duplicate_daily_rows", rebuild=False, sql=[
        f"insert into {FACT} select * from {FACT} where ticker='{{t}}' and trade_date='{{mid}}'",
        f"update {MART} set trading_days=trading_days+1 where ticker='{{t}}' and month_start='{{m}}'"]),
    "wrong_return":   dict(ticker="TM", cause="wrong_monthly_value", rebuild=False, sql=[
        f"update {MART} set monthly_return=monthly_return*-1 where ticker='{{t}}' and month_start='{{m}}'"]),
}


def _dbt(command: str, db_path) -> bool:
    env = {**os.environ, "DUCKDB_PATH": str(db_path)}
    done = subprocess.run(["dbt", command, "--profiles-dir", "."], cwd=checks.ROOT / "dbt_project",
                          env=env, capture_output=True, text=True)
    return done.returncode == 0


def prepare(name: str) -> dict:
    """Create the broken copy for one scenario and note whether the dbt tests notice."""
    s = SCENARIOS[name]
    EVAL_DIR.mkdir(exist_ok=True)
    db = EVAL_DIR / f"{name}.duckdb"
    shutil.copy(checks.DB_PATH, db)
    con = duckdb.connect(str(db))
    # Last finished month: the month before the newest one in the data.
    month = con.execute("select cast(date_trunc('month', max(date)) - interval 1 month as date) "
                        "from raw.prices").fetchone()[0]
    days = [r[0] for r in con.execute(
        "select date from raw.prices where ticker=? and date_trunc('month', date)=? order by 1",
        [s["ticker"], month]).fetchall()]
    values = dict(t=s["ticker"], m=month, mid=days[len(days) // 2], last=days[-1])
    for sql in s["sql"]:
        con.execute(sql.format(**values))
    con.close()
    passed = _dbt("build" if s["rebuild"] else "test", db)
    return {"scenario": name, "ticker": s["ticker"], "month": f"{month:%Y-%m}",
            "expected": s["cause"], "dbt_tests_passed": passed}


def main():
    p = argparse.ArgumentParser(description="Score the agent on data broken on purpose")
    p.add_argument("--prepare", action="store_true", help="only build the broken copies")
    p.add_argument("--only", nargs="+", choices=list(SCENARIOS), default=list(SCENARIOS))
    args = p.parse_args()

    results = []
    for name in args.only:
        row = prepare(name)
        print(f"\n{name}: {row['ticker']} {row['month']} | dbt tests "
              f"{'passed' if row['dbt_tests_passed'] else 'failed'}")
        if not args.prepare:
            rep = investigate(row["ticker"], row["month"], db_path=EVAL_DIR / f"{name}.duckdb")
            row |= {"answer": rep["cause"], "correct": rep["cause"] == row["expected"],
                    "affected_dates": rep.get("affected_dates"),
                    "explanation": rep.get("explanation"), "checks_run": len(rep["steps"])}
            print(f"  expected {row['expected']} | agent said {row['answer']} | "
                  f"{'CORRECT' if row['correct'] else 'WRONG'}")
        results.append(row)
        # Save after every case, so a rate limit never loses finished work.
        path = EVAL_DIR / "prepared.json" if args.prepare else RESULTS
        path.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")

    broken = [r for r in results if r["expected"] != "no_issue"]
    clean = [r for r in results if r["expected"] == "no_issue"]
    print(f"\n===== SUMMARY =====\nBroken cases the dbt tests did not catch: "
          f"{sum(r['dbt_tests_passed'] for r in broken)} of {len(broken)}")
    if not args.prepare:
        found = [r for r in broken if r["answer"] not in ("no_issue", "gave_up")]
        alarms = [r for r in clean if r["answer"] != "no_issue"]
        print(f"Broken cases the agent flagged:           {len(found)} of {len(broken)}")
        print(f"Broken cases with the right cause:        {sum(r['correct'] for r in broken)} of {len(broken)}")
        print(f"False alarms on clean data:               {len(alarms)} of {len(clean)}")
        print(f"Saved to {RESULTS}")


if __name__ == "__main__":
    main()
