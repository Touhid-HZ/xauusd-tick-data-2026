#!/usr/bin/env python3
"""
Weekly refresh pipeline used by the GitHub Action (and handy locally).

Non-destructive design:
  1. The trailing two weeks are moved aside (not deleted) into work/refresh/.
     If re-downloading them fails, the originals are restored — a failed
     download can never remove data from the repository.
  2. New weeks are downloaded with the WAF-aware Python downloader
     (download_ticks_v2.py) up to yesterday UTC. Node/dukascopy-node is no
     longer required.
  3. Rebuilds daily OHLCV, DATA_STATUS.json and the chart.

Usage:  python scripts/update_data.py
Requires: requests, pandas, matplotlib
"""

import datetime as dt
import glob
import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TICK_DIR = os.path.join(REPO, "data", "tick")
REFRESH_DIR = os.path.join(REPO, "work", "refresh")


def main():
    metas = sorted(glob.glob(os.path.join(TICK_DIR, "*.meta.json")))
    if not metas:
        raise SystemExit("no existing data — run the downloader first")

    first = json.load(open(metas[0]))
    dataset_start = first["date_from"]          # e.g. 2026-01-01 (anchor)

    # move the trailing two weeks aside (restored later if download fails)
    os.makedirs(REFRESH_DIR, exist_ok=True)
    moved = []
    for meta_path in metas[-2:]:
        gz = meta_path.replace(".meta.json", ".csv.gz")
        print(f"refreshing week file: {os.path.basename(meta_path)}")
        shutil.move(meta_path, os.path.join(REFRESH_DIR,
                                            os.path.basename(meta_path)))
        if os.path.exists(gz):
            shutil.move(gz, os.path.join(REFRESH_DIR, os.path.basename(gz)))
        moved.append(os.path.basename(meta_path).replace(".meta.json", ""))

    target_to = dt.datetime.now(dt.timezone.utc).date().isoformat()  # exclusive
    print(f"updating {dataset_start} -> {target_to} (exclusive)")
    rc = subprocess.run(
        [sys.executable, os.path.join(HERE, "download_ticks_v2.py"),
         "--from", dataset_start, "--to", target_to,
         "--out-dir", TICK_DIR]).returncode

    if rc != 0:
        print("WARNING: downloader reported failures — checking what we got")
        for name in moved:
            gz_back = os.path.join(REFRESH_DIR, name + ".csv.gz")
            gz_dst = os.path.join(TICK_DIR, name + ".csv.gz")
            if os.path.exists(gz_back) and not os.path.exists(gz_dst):
                print(f"  restore (download failed): {name}")
                shutil.move(gz_back, gz_dst)
                meta_back = os.path.join(REFRESH_DIR, name + ".meta.json")
                if os.path.exists(meta_back):
                    shutil.move(meta_back,
                                os.path.join(TICK_DIR,
                                             name + ".meta.json"))

    # Actual coverage after the refresh. A week's .meta.json is only written
    # when that week downloaded completely, so the newest meta's exclusive
    # end is the truth. Compare it with the target and leave a status file
    # for the workflow: the run must FAIL loudly when the WAF (or anything
    # else) blocked the refresh — a green run with no new data is worse
    # than a red one.
    metas_after = sorted(glob.glob(os.path.join(TICK_DIR, "*.meta.json")))
    if not metas_after:
        raise SystemExit("no week files after refresh — aborting")
    coverage_to = json.load(open(metas_after[-1]))["date_to_exclusive"]
    complete = coverage_to >= target_to
    os.makedirs(os.path.join(REPO, "work"), exist_ok=True)
    with open(os.path.join(REPO, "work", "refresh_status.json"), "w") as f:
        json.dump({"target_to": target_to, "coverage_to": coverage_to,
                   "complete": complete, "downloader_rc": rc}, f, indent=1)
    print(f"refresh coverage: {coverage_to} (target {target_to}) — "
          + ("COMPLETE" if complete else "INCOMPLETE"))
    if not complete:
        print("WARNING: refresh did not reach the target; the workflow "
              "will be marked as failed so the gap is visible.")

    for step in ("build_daily_ohlcv.py", "make_chart.py"):
        r = subprocess.run([sys.executable, os.path.join(HERE, step)])
        if r.returncode != 0:
            raise SystemExit(f"{step} failed")

    # keep the work dir small in CI
    for p in glob.glob(os.path.join(REPO, "work", "csv", "*.csv")):
        os.remove(p)

    print("update pipeline finished")


if __name__ == "__main__":
    main()
