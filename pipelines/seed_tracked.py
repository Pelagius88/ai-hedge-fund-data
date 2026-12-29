"""Seed the tracked-instrument register's non-equity instruments.

Delta #106 follow-on (Technical's ask, 2026-10-20): DIA, SPX, VIX,
BZ=F, WTI, GC=F, DXY, ETH — cited by seats, absent from the bars
store. Seeded from Yahoo through quotes.fetch_bars_yahoo (the
YAHOO_SYMBOL map carries the real series: SPX=^GSPC, VIX=^VIX,
WTI=CL=F settlements, DXY=DX-Y.NYB, ETH=ETH-USD; BZ=F/GC=F/DIA under
their own tickers) over the store's canonical span. Idempotent —
append_bars skips dates already present, so re-running is also the
repair path for multi-day gaps in these Yahoo-native series (the
Nasdaq backfill cannot see them).

Maintenance: backfill.coverage_universe() unions _TRACKED_SET, and
daily_refresh's Yahoo fallback translates through YAHOO_SYMBOL, so
each new session's bar lands via the maintainer's fallback path.

Usage: python3 pipelines/seed_tracked.py [--start YYYY-MM-DD]
                                           [--end YYYY-MM-DD]
"""
from __future__ import annotations

import datetime as _dt
import sys

sys.path.insert(0, "/home/hatch/workspace/ai-hedge-fund-data")

from pipelines.quotes import append_bars, fetch_bars_yahoo  # noqa: E402
from store.schemas import Provenance  # noqa: E402

SYMBOLS = ["DIA", "SPX", "VIX", "BZ=F", "WTI", "GC=F", "DXY", "ETH"]


def main():
    args = sys.argv[1:]
    start = args[args.index("--start") + 1] if "--start" in args \
        else "2020-10-20"
    end = args[args.index("--end") + 1] if "--end" in args \
        else "2026-10-19"
    prov = Provenance(
        source="yahoo-bars",
        fetched_at=_dt.datetime.now(_dt.timezone.utc).isoformat(),
        supersedes=None)
    for sym in SYMBOLS:
        bars = fetch_bars_yahoo(sym, start=start, end=end)
        added = append_bars(sym, bars, prov) if bars else []
        print(f"{sym}: fetched {len(bars)} | appended {len(added)} | "
              f"span {bars[0]['date'] if bars else '-'}.."
              f"{bars[-1]['date'] if bars else '-'} | "
              f"last close {bars[-1]['close'] if bars else '-'}")


if __name__ == "__main__":
    main()
