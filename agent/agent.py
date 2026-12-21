"""
The data quality agent.

Loop: the model picks a check -> Python runs it -> the model reads the result ->
it picks the next check, or files its report.

Investigate one company-month:   python -m agent.agent --ticker TM --month 2026-11
Scan everything, then investigate the flagged ones:
                                 python -m agent.agent --scan --limit 3
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

from agent import checks

MAX_STEPS = 10       # hard stop, so the agent can never loop forever
REPORT_DIR = checks.ROOT / "reports"

CAUSES = {
    "no_issue": "All checks came back clean.",
    "missing_raw_days": "Trading days are absent from raw.prices.",
    "bad_raw_price": "A raw price is impossible or clearly wrong.",
    "placeholder_rows": "Raw rows with zero volume and one repeated price: not a real trading day.",
    "stale_dashboard": "Raw prices were corrected after the dashboard tables were last built.",
    "missing_daily_rows": "Rows exist in raw.prices but not in analytics.fct_daily_prices.",
    "duplicate_daily_rows": "The same day appears more than once in analytics.fct_daily_prices.",
    "wrong_monthly_value": "Daily rows are correct but the monthly table holds a wrong number.",
}

INSTRUCTIONS = f"""You are a data quality investigator for a stock price pipeline.

Data flow: raw.prices (ticker, date, open, high, low, close, volume, ingested_at)
 -> analytics.fct_daily_prices (ticker, trade_date, close_price, volume, daily_return, ingested_at)
 -> analytics.mart_monthly_performance (ticker, month_start, month_close, monthly_return,
    avg_volume, volatility, trading_days), which feeds the dashboard.

Find out whether the dashboard numbers for one company and month can be trusted.
- Start with compare_dashboard_to_raw. Then choose checks based on what you find.
- Matching numbers do NOT prove the data is right: if raw data is bad, both sides are
  wrong in the same way. Before reporting no_issue, also check raw prices and missing days.
- Use run_sql only when the other tools cannot answer your question.
- A large price move alone is not proof of an error. Look at the days around it: a real
  move stays at the new level, a bad price usually jumps back the next day.
- Report only what the tool results show. Never guess a number or a date.
- Finish by calling submit_report exactly once.

Causes you can report:
""" + "\n".join(f"- {name}: {meaning}" for name, meaning in CAUSES.items())

_TICKER_MONTH = {
    "type": "object",
    "properties": {"ticker": {"type": "string"},
                   "month": {"type": "string", "description": "YYYY-MM"}},
    "required": ["ticker", "month"],
}

TOOLS = [
    {"name": "compare_dashboard_to_raw", "parameters": _TICKER_MONTH,
     "description": "Compare the dashboard's monthly numbers with the same numbers recalculated from raw prices."},
    {"name": "compare_daily_rows", "parameters": _TICKER_MONTH,
     "description": "Compare raw prices with the daily table: missing, duplicated or different rows."},
    {"name": "check_missing_days", "parameters": _TICKER_MONTH,
     "description": "Find days when other companies on the same exchange traded but this one has no raw row."},
    {"name": "check_raw_prices", "parameters": _TICKER_MONTH,
     "description": "Find impossible or suspicious raw prices and zero-volume placeholder rows."},
    {"name": "run_sql", "description": "Run one read-only SELECT query (DuckDB SQL).",
     "parameters": {"type": "object", "properties": {"query": {"type": "string"}},
                    "required": ["query"]}},
    {"name": "submit_report", "description": "File the final report. Call this once, at the end.",
     "parameters": {"type": "object",
                    "properties": {
                        "cause": {"type": "string", "enum": list(CAUSES)},
                        "affected_dates": {"type": "array", "items": {"type": "string"},
                                           "description": "YYYY-MM-DD dates, empty if none"},
                        "explanation": {"type": "string",
                                        "description": "2-3 plain sentences with the evidence"},
                        "suggested_fix": {"type": "string"}},
                    "required": ["cause", "affected_dates", "explanation", "suggested_fix"]}},
]

TOOL_FUNCTIONS = {
    "compare_dashboard_to_raw": checks.compare_dashboard_to_raw,
    "compare_daily_rows": checks.compare_daily_rows,
    "check_missing_days": checks.check_missing_days,
    "check_raw_prices": checks.check_raw_prices,
    "run_sql": checks.run_sql,
}


def run_tool(db_path, name: str, args: dict) -> dict:
    """Run one tool. Errors go back to the model so it can try something else."""
    if name not in TOOL_FUNCTIONS:
        return {"error": f"Unknown tool: {name}"}
    try:
        return TOOL_FUNCTIONS[name](db_path, **args)
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def investigate(ticker: str, month: str, db_path=checks.DB_PATH, chat=None, verbose=True) -> dict:
    """Run the agent on one company-month and return its report."""
    if chat is None:
        from agent.gemini import GeminiChat
        chat = GeminiChat(INSTRUCTIONS, TOOLS)

    steps = []
    text, calls = chat.send_text(f"Investigate ticker {ticker} for month {month}.")
    for _ in range(MAX_STEPS):
        if not calls:                       # the model wrote text instead of using a tool
            text, calls = chat.send_text("Continue. Use a tool, or finish with submit_report.")
            continue
        results = []
        for call in calls:
            if call["name"] == "submit_report":
                report = call["args"]
                if report.get("cause") in CAUSES:
                    return {"ticker": ticker, "month": month, **report, "steps": steps}
                results.append((call, {"error": f"cause must be one of {list(CAUSES)}"}))
                continue
            if verbose:
                print(f"  -> {call['name']} {json.dumps(call['args'])}")
            result = run_tool(db_path, call["name"], call["args"])
            steps.append({"tool": call["name"], "args": call["args"], "result": result})
            results.append((call, result))
        text, calls = chat.send_results(results)
    return {"ticker": ticker, "month": month, "cause": "gave_up", "affected_dates": [],
            "explanation": f"No report after {MAX_STEPS} steps.", "suggested_fix": "Check by hand.",
            "steps": steps}


def save_report(report: dict) -> Path:
    REPORT_DIR.mkdir(exist_ok=True)
    path = REPORT_DIR / f"{report['ticker']}_{report['month']}.md"
    dates = ", ".join(report.get("affected_dates") or []) or "none"
    lines = [f"# {report['ticker']} {report['month']}: {report['cause']}", "",
             f"**Affected dates:** {dates}", "", report.get("explanation", ""), "",
             f"**Suggested fix:** {report.get('suggested_fix', '')}", "", "## Checks the agent ran", ""]
    for i, s in enumerate(report["steps"], 1):
        lines += [f"{i}. `{s['tool']}` {json.dumps(s['args'])}", "", "```json",
                  json.dumps(s["result"], indent=2), "```", ""]
    lines.append(f"_Generated {datetime.now():%Y-%m-%d %H:%M}_")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def main():
    p = argparse.ArgumentParser(description="Data quality agent")
    p.add_argument("--ticker")
    p.add_argument("--month", help="YYYY-MM")
    p.add_argument("--scan", action="store_true", help="check everything, investigate what is flagged")
    p.add_argument("--limit", type=int, default=3, help="most cases to investigate in a scan")
    args = p.parse_args()

    if args.scan:
        flagged = checks.scan(checks.DB_PATH)
        print(f"Scan flagged {len(flagged)} company-months. Investigating up to {args.limit}.")
        targets = [(f["ticker"], f["month"]) for f in flagged[: args.limit]]
    elif args.ticker and args.month:
        targets = [(args.ticker, args.month)]
    else:
        p.error("give --ticker and --month, or --scan")

    for ticker, month in targets:
        print(f"\nInvestigating {ticker} {month}")
        report = investigate(ticker, month)
        print(f"  Cause: {report['cause']}\n  {report['explanation']}\n  Fix: {report['suggested_fix']}")
        print(f"  Saved: {save_report(report)}")


if __name__ == "__main__":
    main()
