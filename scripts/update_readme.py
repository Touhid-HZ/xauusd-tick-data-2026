#!/usr/bin/env python3
"""Regenerate the number-bearing parts of README.md and llms.txt from
DATA_STATUS.json + data/daily/XAUUSD_2026_daily_ohlcv.csv.

Run by the weekly workflow after the data refresh so the docs can never
go stale again. Every replacement must match exactly once — if the README
wording changes, the script fails loudly instead of silently skipping.

Usage:  python scripts/update_readme.py            (paths relative to repo)
"""
import csv
import datetime as dt
import json
import os
import re
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def fmt(n):
    return f"{n:,}"


def patch(text, pattern, repl, label, count=1):
    new, n = re.subn(pattern, repl, text, count=count)
    if n != count:
        raise SystemExit(f"update_readme: pattern not found ({n}/{count}): {label}")
    return new


def main():
    status = json.load(open(os.path.join(REPO, "DATA_STATUS.json")))
    daily_path = os.path.join(REPO, "data", "daily", "XAUUSD_2026_daily_ohlcv.csv")
    rows = list(csv.DictReader(open(daily_path)))

    totals = status["totals"]
    ticks = totals["ticks"]
    days = totals["days_with_ticks"]
    weekdays = totals["weekdays_with_ticks"]
    sundays = totals["sundays_with_ticks"]
    nfiles = totals["weekly_files"]
    mb = totals["compressed_mb"]
    to_excl = status["coverage"]["to_exclusive"]          # e.g. 2026-12-21
    last_tick = status["coverage"]["last_tick_utc"]        # e.g. 2026-12-20 23:59:59.915
    last_day = dt.date.fromisoformat(last_tick[:10])
    last_week = max(f["week"] for f in status["files"])

    # ---- monthly aggregation (mean of daily avg_spread, like the original table)
    by_month = defaultdict(list)
    for r in rows:
        by_month[r["date"][:7]].append(r)
    table_rows = []
    for m in sorted(by_month):
        rs = by_month[m]
        mt = sum(int(r["ticks"]) for r in rs)
        hi = max(float(r["high"]) for r in rs)
        lo = min(float(r["low"]) for r in rs)
        sp = sum(float(r["avg_spread"]) for r in rs) / len(rs)
        table_rows.append(f"| {m} | {len(rs)} | {fmt(mt)} | {hi:,.2f} | "
                          f"{lo:,.2f} | {sp:.2f} |")
    table = ("| Month | Days | Ticks | High ($) | Low ($) | Avg spread ($) |\n"
             "|---|---:|---:|---:|---:|---:|\n"
             + "\n".join(table_rows) + "\n"
             + f"| **Total** | **{days}** | **{fmt(ticks)}** | "
               f"**{status['price_range_usd_per_oz']['high']:,.2f}** | "
               f"**{status['price_range_usd_per_oz']['low']:,.2f}** | — |")

    busiest_day = max(rows, key=lambda r: int(r["ticks"]))
    bw = max(status["files"], key=lambda f: f["rows"])
    bw_month = MONTHS[dt.date.fromisoformat(bw["date_from"]).month - 1]
    density = round(ticks / days, -3)
    per_sec = ticks / days / 86400
    # months of the year elapsed by the last trading day (floor, min 1)
    months_spanned = max(1, int((last_day - dt.date(last_day.year, 1, 1)).days / 30.44))

    readme_path = os.path.join(REPO, "README.md")
    t = open(readme_path).read()

    t = patch(t, r"\*\*[\d,]+ real ticks\*\*",
              f"**{fmt(ticks)} real ticks**", "headline ticks")
    t = patch(t, r"\| \*\*Coverage\*\* \| 2026-01-01 → [\d-]+ \(UTC\), "
                 r"data through [A-Z][a-z]+ \d+ close",
              f"| **Coverage** | 2026-01-01 → {to_excl} (UTC), data through "
              f"{MONTHS[last_day.month - 1]} {last_day.day} close",
              "coverage row")
    t = patch(t, r"\| \*\*Total ticks\*\* \| [\d,]+ \|",
              f"| **Total ticks** | {fmt(ticks)} |", "total ticks row")
    t = patch(t, r"\| \*\*Days with data\*\* \| \d+ \(\d+ weekdays \+ \d+ Sundays\)",
              f"| **Days with data** | {days} ({weekdays} weekdays + "
              f"{sundays} Sundays)", "days row")
    t = patch(t, r"\| \*\*Package size\*\* \| ~\d+ MB compressed \(\d+ weekly",
              f"| **Package size** | ~{round(mb)} MB compressed ({nfiles} weekly",
              "package size row")
    t = patch(t, r"XAUUSD_2026_w\d+\.csv\.gz   ← final \(partial\) week",
              f"XAUUSD_2026_w{last_week:02d}.csv.gz   ← final (partial) week",
              "tree final week")
    t = patch(t, r"without loading \d+M rows at once",
              f"without loading {round(ticks / 1e6):.0f}M rows at once",
              "streaming rows")
    t = patch(t,
              r"\| Month \| Days \| Ticks \| High \(\$\) \| Low \(\$\) \| "
              r"Avg spread \(\$\) \|\n\|---\|---:\|---:\|---:\|---:\|---:\|"
              r"\n(?:\| 2026-\d\d \|[^\n]*\|\n)+\| \*\*Total\*\* \|[^\n]*\|",
              table, "monthly table")
    t = patch(t, r"Busiest trading day: \*\*[\d-]+ with [\d,]+ ticks\*\*",
              f"Busiest trading day: **{busiest_day['date']} with "
              f"{fmt(int(busiest_day['ticks']))} ticks**", "busiest day")
    t = patch(t, r"Busiest week: `w\d+` \([^)]*\) with [\d,]+ ticks\.",
              f"Busiest week: `w{bw['week']:02d}` ({bw_month}) with "
              f"{fmt(bw['rows'])} ticks.", "busiest week")
    t = patch(t, r"Average density: ~[\d,]+ ticks per trading day "
                 r"\(≈ [\d.]+ ticks per second",
              f"Average density: ~{fmt(int(density))} ticks per trading day "
              f"(≈ {per_sec:.1f} ticks per second", "density line")
    t = patch(t, r"all \d+ files,\n  all [\d,]+ rows",
              f"all {nfiles} files,\n  all {fmt(ticks)} rows", "verify counts")
    t = patch(t, r"~\d+ MB for the whole year so far",
              f"~{round(mb)} MB for the whole year so far", "FAQ size")
    t = patch(t, r"~\d+ million rows for \d+\+ months",
              f"~{round(ticks / 1e6):.0f} million rows for {months_spanned}+ months",
              "FAQ rows")

    open(readme_path, "w").write(t)

    # ---- llms.txt one-line summary
    llms_path = os.path.join(REPO, "llms.txt")
    t = open(llms_path).read()
    t = patch(t, r"- ~[\d.]+ million ticks, 2026-01-01 through [\d-]+ \(UTC\)",
              f"- ~{ticks / 1e6:.1f} million ticks, 2026-01-01 through "
              f"{last_day} (UTC)", "llms summary")
    open(llms_path, "w").write(t)

    # ---- CITATION.cff description
    cite_path = os.path.join(REPO, "CITATION.cff")
    if os.path.exists(cite_path):
        t = open(cite_path).read()
        t = patch(t, r"~\d+ million ticks",
                  f"~{round(ticks / 1e6):.0f} million ticks", "citation ticks")
        open(cite_path, "w").write(t)

    print(f"README.md + llms.txt refreshed: {fmt(ticks)} ticks, {days} days, "
          f"{nfiles} weekly files, coverage -> {to_excl}")


if __name__ == "__main__":
    main()
