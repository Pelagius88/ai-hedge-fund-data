"""Bars coverage sweep (Delta #106, 2026-10-20).

Census of every covered name's bars series against the NYSE trading
calendar (backfill.expected_trading_days — the exchange calendar, not
other names' bars):

  * interior gaps — expected sessions inside the name's own span that
    the store lacks, compressed to ranges (backfill.find_gaps);
  * late starts — names whose first bar sits >20 sessions after the
    store floor (2020-10-20). A late start is either a genuine recent
    listing or a truncated series (the CDNS class). The adjudication
    is the source itself: one fetch from the floor through the bars
    pipeline — bars that come back prove the truncation and land via
    append_bars; a source that starts at the listing proves the
    listing. Unfilled stays unfilled and is reported, per the
    backfill module's own doctrine.

Flags: any name >5 sessions short of expected (interior missing +
unexplained late start). Writes the sweep record JSON; with --fix,
runs the backfills and re-censuses so the record carries before/after.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, "/home/hatch/workspace/ai-hedge-fund-data")

from pipelines.backfill import (expected_trading_days, find_gaps,  # noqa: E402
                                backfill)
from pipelines.key_stats import load_bars  # noqa: E402
from pipelines.quotes import fetch_bars, append_bars  # noqa: E402
from store.schemas import Provenance  # noqa: E402

APP_DB = Path.home() / "workspace/ts-spaces/mica-console/app.db"
OUT = (Path.home() / "workspace/goals/fully-autonomous-investment-system"
       / "hidden_files/store_repairs/bars_coverage_sweep_2026-10-20.json")
STORE_FLOOR = "2020-10-20"
FLAG_THRESHOLD = 5
LATE_START_SESSIONS = 20


def census(series, calendar):
    rows = {}
    for sym, rows_ in series.items():
        dates = sorted(r["date"] for r in rows_)
        if not dates:
            rows[sym] = {"bars": 0, "flag": "NO BARS AT ALL"}
            continue
        first, last = dates[0], dates[-1]
        expected = [d for d in calendar if first <= d <= last]
        have = set(dates)
        missing = [d for d in expected if d not in have]
        ranges = []
        for d in missing:
            if ranges and ranges[-1]["end"] == _prev_cal(calendar, d):
                ranges[-1]["end"] = d
                ranges[-1]["days"] += 1
            else:
                ranges.append({"start": d, "end": d, "days": 1})
        floor_idx = calendar.index(first) if first in calendar else None
        rows[sym] = {
            "bars": len(dates), "first_bar": first, "last_bar": last,
            "expected_in_span": len(expected),
            "interior_missing": len(missing), "gap_ranges": ranges,
            "sessions_after_floor_at_first_bar": floor_idx,
        }
    return rows


def _prev_cal(calendar, d):
    i = calendar.index(d)
    return calendar[i - 1] if i > 0 else None


def main():
    fix = "--fix" in sys.argv
    db = sqlite3.connect(f"file:{APP_DB}?mode=ro", uri=True)
    covered = sorted(r[0] for r in
                     db.execute("SELECT symbol FROM coverage_universe"))
    db.close()
    series = load_bars(set(covered))
    store_last = max(r["date"] for rows in series.values() for r in rows)
    calendar = expected_trading_days(STORE_FLOOR, store_last)
    before = census(series, calendar)

    flagged = {}
    for sym, r in before.items():
        if r.get("flag"):
            flagged[sym] = {**r, "kind": "no bars"}
        elif r["interior_missing"] > FLAG_THRESHOLD:
            flagged[sym] = {**r, "kind": "interior gaps"}
        elif (r["sessions_after_floor_at_first_bar"] or 0) \
                > LATE_START_SESSIONS:
            flagged[sym] = {**r, "kind": "late start — adjudicate"}
    print(f"universe {len(covered)} | store_last {store_last} | "
          f"flagged {len(flagged)}: {sorted(flagged)}")

    fixes = {}
    if fix:
        for sym, r in sorted(flagged.items()):
            entry = {}
            if r["kind"] in ("interior gaps", "no bars"):
                rep = backfill(sym)
                entry["backfill_added"] = rep.get("added")
            if r["kind"] == "late start — adjudicate" \
                    or r["kind"] == "no bars":
                bars = fetch_bars(sym, start=STORE_FLOOR,
                                  end=r.get("first_bar") or store_last)
                if bars:
                    added = append_bars(sym, bars,
                                        Provenance(source="nasdaq-bars"))
                    entry["floor_fetch_added"] = len(added)
                else:
                    entry["floor_fetch_added"] = 0
                # the floor fetch may extend the span; sweep any
                # interior stragglers on the extended span too
                rep2 = backfill(sym)
                entry["interior_backfill_added"] = rep2.get("added")
            fixes[sym] = entry
            print("fix", sym, entry)
        series = load_bars(set(covered))
        after = census(series, calendar)
    else:
        after = None

    record = {
        "delta": "106 — bars-store close-coverage sweep",
        "date": "2026-10-20",
        "calendar": "NYSE trading calendar via backfill.expected_trading_"
                    "days (static 2020-2027 calendar with observed-day "
                    "rules + one-off closures) — exchange ground truth, "
                    "not other names' bars",
        "store_floor": STORE_FLOOR, "store_last_session": store_last,
        "universe": len(covered), "flag_threshold_sessions": FLAG_THRESHOLD,
        "flagged_before": flagged,
        "fixes": fixes,
        "flagged_after": ({s: after[s] for s in flagged
                           if after[s].get("interior_missing", 0)
                           > FLAG_THRESHOLD
                           or (after[s].get(
                               "sessions_after_floor_at_first_bar") or 0)
                           > LATE_START_SESSIONS}
                          if after else None),
        "census_after": ({s: {"bars": r["bars"], "first_bar": r.get("first_bar"),
                              "interior_missing": r.get("interior_missing")}
                          for s, r in after.items()} if after else None),
    }
    OUT.write_text(json.dumps(record, indent=1, sort_keys=True))
    print("record:", OUT)
    if after:
        still = record["flagged_after"]
        print("still flagged after fix:", sorted(still))


if __name__ == "__main__":
    main()
