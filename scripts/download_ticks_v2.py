#!/usr/bin/env python3
"""
XAUUSD tick downloader — WAF-aware v2 (python, no Node).

Same output as the original download_ticks.py (weekly .csv.gz + .meta.json,
identical schema), but built around Dukascopy's AWS-WAF behaviour observed
from this network:

  * warm keep-alive connections answer in ~0.2s when healthy
  * after sustained load the WAF answers 503 (107B) for a while, then clears

Strategy: a global circuit breaker. On any 503/429 every worker parks, the
whole process cools down COOLDOWN_S, then the blocked hour is re-queued
(never counted as a failure). Hours only count as *failed* (week retried by
the pass wrapper) when they time out 3 times while the breaker is healthy.

Usage:
    python download_ticks_v2.py --from 2026-01-01 --to 2026-12-07 \
        --out-dir data/tick --workers 6
"""
import argparse
import datetime as dt
import gzip
import json
import lzma
import os
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

BASE_URL = ("https://datafeed.dukascopy.com/datafeed/{instrument}/{year}/"
            "{month:02d}/{day:02d}/{hour:02d}h_ticks.bi5")
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
RECORD = struct.Struct(">IIIff")   # ms-offset, ask, bid, askVol, bidVol
POINT = 0.001                      # XAUUSD price scale (1/1000)
ATTEMPTS = 8
TIMEOUT = 15
COOLDOWN_S = 20                    # start; doubles on immediate re-block
COOLDOWN_MAX = 180
COOLDOWN_RESET_OK = 25             # healthy requests after which cooldown resets
REQUEUE_DELAY = 3

_tls = threading.local()
# circuit breaker
_cb_lock = threading.Lock()
_cb_blocked = False
_cb_until = 0.0
_cb_level = COOLDOWN_S
_cb_healthy = 0
_stats = {"ok": 0, "empty": 0, "blocked": 0, "fail": 0, "bytes": 0}
_stats_lock = threading.Lock()
_last_report = 0.0


def breaker_is_blocked():
    global _cb_blocked
    with _cb_lock:
        if _cb_blocked and time.monotonic() >= _cb_until:
            _cb_blocked = False      # cooldown over
        return _cb_blocked


def breaker_trip():
    """Called on 503/429: park everyone; cooldown doubles if unhealthy."""
    global _cb_blocked, _cb_until, _cb_level, _cb_healthy
    with _cb_lock:
        if _cb_healthy >= COOLDOWN_RESET_OK:
            _cb_level = COOLDOWN_S
            _cb_healthy = 0
        else:
            _cb_level = min(_cb_level * 2, COOLDOWN_MAX)
        _cb_healthy = 0
        _cb_until = time.monotonic() + _cb_level
        _cb_blocked = True
        wake = _cb_until
    time.sleep(wake - time.monotonic() + 0.5)


def breaker_healthy():
    global _cb_healthy
    with _cb_lock:
        _cb_healthy += 1


def get_session():
    if not hasattr(_tls, "session"):
        s = requests.Session()
        s.headers.update({"User-Agent": USER_AGENT})
        _tls.session = s
    return _tls.session


def hours_to_probe(day):
    wd = day.weekday()
    if wd == 5:                    # Saturday
        return []
    if wd == 6:                    # Sunday
        return range(18, 24)
    return range(0, 24)


def fmt_price(raw):
    return f"{raw // 1000}.{raw % 1000:03d}"


def maybe_report(force=False):
    global _last_report
    with _stats_lock:
        now = time.time()
        if force or now - _last_report > 60:
            _last_report = now
            print(f"    [stats] ok={_stats['ok']} empty={_stats['empty']} "
                  f"blocked-503={_stats['blocked']} failed={_stats['fail']} "
                  f"dl={_stats['bytes']/1e6:.0f}MB", flush=True)


def fetch_hour(instrument, day, hour):
    """Download+decode one hourly bi5.
    Returns ('ok'|'empty', rows) or ('blocked', None) or ('fail', None)."""
    url = BASE_URL.format(instrument=instrument, year=day.year,
                          month=day.month - 1, day=day.day, hour=hour)
    base_ms = int(dt.datetime(day.year, day.month, day.day, hour,
                              tzinfo=dt.timezone.utc).timestamp() * 1000)
    day_prefix = f"{day:%Y-%m-%d} "
    attempts = 0
    while True:
        if breaker_is_blocked():
            time.sleep(1)
            continue
        attempts += 1
        try:
            r = get_session().get(url, timeout=TIMEOUT)
            if r.status_code in (429, 503):
                with _stats_lock:
                    _stats["blocked"] += 1
                breaker_trip()
                attempts -= 1          # do not count blocked tries
                continue
            if r.status_code == 404:
                with _stats_lock:
                    _stats["empty"] += 1
                return "empty", []
            r.raise_for_status()
            raw = r.content
            if not raw:
                with _stats_lock:
                    _stats["empty"] += 1
                return "empty", []
            data = lzma.decompress(raw)
            if len(data) % RECORD.size != 0:
                raise ValueError(f"bi5 size {len(data)} not multiple of 20")
            n = len(data) // RECORD.size
            rows = []
            for i in range(n):
                ms, ask, bid, av, bv = RECORD.unpack_from(data, i * RECORD.size)
                stamp = (f"{day_prefix}{hour:02d}:{ms // 60000:02d}:"
                         f"{(ms % 60000) // 1000:02d}.{ms % 1000:03d}")
                rows.append((stamp, fmt_price(ask), fmt_price(bid),
                             f"{av:.6f}", f"{bv:.6f}"))
            rows.sort(key=lambda x: x[0])
            with _stats_lock:
                _stats["ok"] += 1
                _stats["bytes"] += len(raw)
            breaker_healthy()
            return "ok", rows
        except Exception as e:
            if attempts >= ATTEMPTS:
                print(f"    FAILED {day} {hour:02d}h ({type(e).__name__})",
                      flush=True)
                with _stats_lock:
                    _stats["fail"] += 1
                return "fail", None
            time.sleep(4)


def download_hours(pool, instrument, hours):
    """Fetch a batch of (day, hour) pairs. Returns (rows, blocked_hours, failed_hours)."""
    rows, blocked, failed = [], [], []
    futures = {pool.submit(fetch_hour, instrument, d, h): (d, h) for d, h in hours}
    for fut in as_completed(futures):
        d, h = futures[fut]
        status, r = fut.result()
        if status in ("ok", "empty"):
            rows.extend(r)
        elif status == "blocked":
            blocked.append((d, h))
        else:
            failed.append((d, h))
    rows.sort(key=lambda x: x[0])
    return rows, blocked, failed


def day_stats(rows):
    if not rows:
        return None
    mids = [(float(r[1]) + float(r[2])) / 2 for r in rows]
    spreads = [float(r[1]) - float(r[2]) for r in rows]
    return {
        "date": rows[0][0][:10],
        "ticks": len(rows),
        "first_tick": rows[0][0],
        "last_tick": rows[-1][0],
        "open": round(mids[0], 3),
        "high": round(max(mids), 3),
        "low": round(min(mids), 3),
        "close": round(mids[-1], 3),
        "ask_volume_m": round(sum(float(r[3]) for r in rows), 6),
        "bid_volume_m": round(sum(float(r[4]) for r in rows), 6),
        "avg_spread": round(sum(spreads) / len(spreads), 4),
    }


def weeks_between(start, end_exclusive):
    i = 0
    cur = start
    while cur < end_exclusive:
        i += 1
        nxt = cur + dt.timedelta(days=7)
        yield i, cur, min(nxt, end_exclusive)
        cur = nxt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--instrument", default="XAUUSD")
    ap.add_argument("--from", dest="date_from", required=True)
    ap.add_argument("--to", dest="date_to", required=True)
    ap.add_argument("--out-dir", default="data/tick")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--gzip-level", type=int, default=6)
    args = ap.parse_args()

    start = dt.date.fromisoformat(args.date_from)
    end_day = dt.date.fromisoformat(args.date_to)
    year_tag = start.year
    os.makedirs(args.out_dir, exist_ok=True)

    incomplete_weeks = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for widx, wstart, wend in weeks_between(start, end_day):
            gz_name = f"{args.instrument}_{year_tag}_w{widx:02d}.csv.gz"
            gz_path = os.path.join(args.out_dir, gz_name)
            meta_path = os.path.join(args.out_dir,
                                     gz_name.replace(".csv.gz", ".meta.json"))
            if os.path.exists(gz_path) and os.path.exists(meta_path):
                continue

            t0 = time.time()
            print(f"[w{widx:02d}] {wstart} -> {wend}: downloading ...", flush=True)
            tmp_path = gz_path + ".tmp"
            week_rows = 0
            failed_hours = []
            day_aggs = []
            all_prices = []

            # queue of (day, hour) work
            work = []
            day = wstart
            while day < wend:
                for h in hours_to_probe(day):
                    work.append((day, h))
                day += dt.timedelta(days=1)

            all_rows = []
            while work:
                rows, blocked, failed = download_hours(
                    pool, args.instrument, work)
                all_rows.extend(rows)
                failed_hours += [f"{d:%Y-%m-%d} {h:02d}h" for d, h in failed]
                work = blocked
                if blocked:
                    time.sleep(REQUEUE_DELAY)
                    print(f"    [waf] {len(blocked)} hours re-queued "
                          f"after cooldown", flush=True)
                maybe_report()

            if failed_hours:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                print(f"[w{widx:02d}] INCOMPLETE — {len(failed_hours)} failed "
                      f"hours: {failed_hours[:5]}", flush=True)
                incomplete_weeks += 1
                continue

            all_rows.sort(key=lambda x: x[0])
            with gzip.open(tmp_path, "wt", newline="",
                           compresslevel=args.gzip_level) as f:
                f.write("timestamp,ask,bid,ask_volume,bid_volume\n")
                for r in all_rows:
                    f.write(",".join(r) + "\n")
            week_rows = len(all_rows)
            # recompute day stats for sidecars (identical to v1 output)
            by_day = {}
            for r in all_rows:
                by_day.setdefault(r[0][:10], []).append(r)
            for d in sorted(by_day):
                st = day_stats(by_day[d])
                if st:
                    day_aggs.append(st)
                    all_prices += [st["high"], st["low"]]

            os.replace(tmp_path, gz_path)
            size = os.path.getsize(gz_path)
            first_ts = day_aggs[0]["first_tick"] if day_aggs else None
            last_ts = day_aggs[-1]["last_tick"] if day_aggs else None
            meta = {
                "file": gz_name,
                "instrument": args.instrument,
                "week_index": widx,
                "date_from": f"{wstart:%Y-%m-%d}",
                "date_to_exclusive": f"{wend:%Y-%m-%d}",
                "rows": week_rows,
                "compressed_bytes": size,
                "first_tick_utc": first_ts,
                "last_tick_utc": last_ts,
                "trading_days": len(day_aggs),
                "price_high": round(max(all_prices), 3) if all_prices else None,
                "price_low": round(min(all_prices), 3) if all_prices else None,
                "days": day_aggs,
                "source": "Dukascopy Bank SA public data feed (bi5, decoded)",
                "schema": "timestamp,ask,bid,ask_volume,bid_volume (UTC, ms)",
            }
            with open(meta_path, "w") as f:
                json.dump(meta, f, indent=1)
            print(f"[w{widx:02d}] done: {week_rows:,} ticks, "
                  f"{size / 1e6:.1f} MB gz, {time.time() - t0:.0f}s", flush=True)
            maybe_report()

    maybe_report(force=True)
    if incomplete_weeks:
        print(f"\n{incomplete_weeks} week(s) incomplete — re-run to retry.",
              flush=True)
        sys.exit(1)
    print("\nAll weeks complete.", flush=True)


if __name__ == "__main__":
    main()
