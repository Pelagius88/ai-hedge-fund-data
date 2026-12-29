"""The one quote pipeline.

Every consumer calls get_bars(). Nobody fetches their own copy — a second copy
of the same data is a bug.

Source: Nasdaq historical API (api.nasdaq.com). Bars land in the canonical
`bars` table with provenance; corporate actions detected during ingestion are
flagged in `corporate_actions` (adjustment itself is Stage 1 step 3).
"""
from __future__ import annotations

import datetime as _dt
import json as _json
import subprocess as _sp
import time as _time

from store.canonical import CanonicalStore
from store.schemas import Bar, CorporateAction, Provenance

_store = CanonicalStore()

_NASDAQ_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
_ASSET_CLASSES = ("stocks", "etf", "mutualfunds")
_SPLIT_RATIOS = (2.0, 3.0, 4.0, 5.0, 10.0, 20.0, 0.5, 1 / 3, 0.25, 0.2, 0.1, 0.05)


def _fetch_nasdaq(symbol: str, fromdate: str, assetclass: str, tries: int = 2) -> list[dict] | None:
    """curl (never urllib — it hangs through the proxy) with --max-time."""
    url = (
        f"https://api.nasdaq.com/api/quote/{symbol}/historical"
        # limit must exceed the full store history (~1,515 sessions from
        # the 2020-10-20 floor): at 1500 a full-history fetch silently
        # truncated the oldest ~15 sessions, so a zero-row name could
        # never be seeded at peer parity (DE/GILD, Investments #2303,
        # 2026-10-31).
        f"?assetclass={assetclass}&fromdate={fromdate}&limit=10000"
    )
    for attempt in range(tries):
        try:
            out = _sp.run(
                ["curl", "-s", "--max-time", "30", "-H", f"User-Agent: {_NASDAQ_UA}",
                 "-H", "Accept: application/json", url],
                capture_output=True, text=True, timeout=45,
            )
            d = _json.loads(out.stdout or "{}")
            rows = ((d.get("data") or {}).get("tradesTable") or {}).get("rows") or []
            if rows:
                return rows
        except Exception:
            pass
        _time.sleep(1 + attempt)
    return None


def _parse_row(r: dict) -> dict | None:
    """Nasdaq row -> normalized bar fields. Returns None on unparseable."""
    try:
        m, dd, y = r["date"].split()[0].split("/")
        iso = f"{y}-{m.zfill(2)}-{dd.zfill(2)}"

        def num(v):
            return float(str(v).replace("$", "").replace(",", "").strip())

        return {
            "date": iso,
            "open": num(r["open"]),
            "high": num(r["high"]),
            "low": num(r["low"]),
            "close": num(r["close"]),
            "volume": int(str(r["volume"]).replace(",", "").strip() or 0),
        }
    except (KeyError, ValueError, AttributeError):
        return None


def fetch_bars(symbol: str, start: str | None = None, end: str | None = None) -> list[dict]:
    """Fetch daily bars from Nasdaq. Returns oldest-first list of bar dicts.

    Tries asset classes stocks -> etf -> mutualfunds. `start` bounds the
    fromdate sent to Nasdaq (YYYY-MM-DD); `end` filters the returned rows.
    """
    sym = symbol.upper()
    fromdate = start or (_dt.date.today() - _dt.timedelta(days=400)).isoformat()
    rows = None
    for cls in _ASSET_CLASSES:
        rows = _fetch_nasdaq(sym, fromdate, cls)
        if rows:
            break
        _time.sleep(0.5)
    if not rows:
        return []
    bars = [b for b in (_parse_row(r) for r in rows) if b]
    if end:
        bars = [b for b in bars if b["date"] <= end]
    return sorted(bars, key=lambda b: b["date"])


def _existing_dates(symbol: str) -> set[str]:
    recs = _store.current("bars", where={"symbol": symbol.upper()})
    return {r["date"] for r in recs}


def append_bars(symbol: str, bars: list[dict], provenance: Provenance | dict,
                _seen: set[str] | None = None) -> list[str]:
    """Idempotent append: skips (symbol, date) pairs already in the store.

    Returns the record_ids of newly appended bars (empty list = all dupes).

    `_seen` is an optional caller-maintained set of the symbol's existing
    bar dates. Pass it when the caller already holds a date index (e.g. the
    daily refresh builds one in-memory map for the whole run): the default
    path re-scans the entire bars table (~285MB, ~24s) on EVERY call, which
    made per-symbol appends the refresh bottleneck. When `_seen` is given it
    is updated in place with the newly appended dates, so repeat calls in
    the same run stay consistent. Callers must serialize appends that share
    one `_seen` set (the daily refresh does, under its append lock).
    """
    sym = symbol.upper()
    if isinstance(provenance, dict):
        provenance = Provenance(**provenance)
    seen = _seen if _seen is not None else _existing_dates(sym)
    fresh = [b for b in bars if b["date"] not in seen]
    if not fresh:
        return []
    records = [Bar(symbol=sym, provenance=provenance, **b) for b in fresh]
    ids = _store.append_many("bars", records)
    if _seen is not None:
        seen.update(b["date"] for b in fresh)
    return ids


def latest_close(symbol: str) -> dict | None:
    """Most recent bar for symbol, or None if the store has nothing."""
    recs = _store.current("bars", where={"symbol": symbol.upper()})
    if not recs:
        return None
    return max(recs, key=lambda r: r["date"])


def get_bars(symbol: str, start: str, end: str) -> list[dict]:
    """THE function every consumer calls. Daily bars in [start, end], oldest first."""
    recs = _store.current("bars", where={"symbol": symbol.upper()})
    return sorted(
        (r for r in recs if start <= r["date"] <= end),
        key=lambda r: r["date"],
    )


def detect_splits(symbol: str, bars: list[dict], provenance: Provenance | dict) -> list[str]:
    """Flag clean-ratio overnight gaps as split candidates in corporate_actions.

    Detection only — no price adjustment (that's Stage 1 step 3). Returns
    the record_ids of flagged actions.
    """
    sym = symbol.upper()
    if isinstance(provenance, dict):
        provenance = Provenance(**provenance)
    ordered = sorted(bars, key=lambda b: b["date"])
    flagged = []
    for prev, cur in zip(ordered, ordered[1:]):
        if not prev["close"]:
            continue
        ratio = cur["open"] / prev["close"]
        for target in _SPLIT_RATIOS:
            if abs(ratio - target) / target < 0.01:
                # ratio is the overnight gap (0.1 for a 10:1 split); store
                # the split factor in schema convention (10.0 for 10:1).
                flagged.append(
                    CorporateAction(
                        symbol=sym, date=cur["date"], action="split",
                        ratio=round(1.0 / target, 6), provenance=provenance,
                    )
                )
                break
    if not flagged:
        return []
    return _store.append_many("corporate_actions", flagged)


# ------------------------------------------------------------ Yahoo source
# Store symbols whose bars come from Yahoo, mapped to the Yahoo ticker
# that actually carries the series. Seeded 2026-10-20 for the tracked-
# instrument register (Delta #106 follow-on, Technical's ask): the
# indices, the futures legs Macro grades, WTI, and ETH have no Nasdaq
# series; DIA is seeded from Yahoo for floor depth but is NOT in this
# map (its Yahoo ticker is DIA itself and Nasdaq maintains it daily).
YAHOO_SYMBOL = {
    "SPX": "^GSPC",      # S&P 500 index
    "VIX": "^VIX",       # CBOE volatility index
    "BZ=F": "BZ=F",      # Brent front month (Macro's written symbol)
    "WTI": "CL=F",       # WTI front month settlements
    "GC=F": "GC=F",      # COMEX gold front month
    "DXY": "DX-Y.NYB",   # dollar index
    "ETH": "ETH-USD",    # ether spot
}


def _yahoo_completed_cap(sym: str) -> _dt.date:
    """Last bar date that is certainly COMPLETE right now (Investments
    #2357, 2026-11-02). Yahoo's v8 chart endpoint serves the in-progress
    session's stub bar and, for front-month futures in evening hours,
    bars dated AFTER the last completed ET session (2026-11-01: a
    keeper read GC=F/BZ=F/CL=F/DXY bars dated 2026-11-02 whose closes
    conflicted with the verified Oct 30 session). Completed-only rule:
    ETH (24/7, bar dated D completes 00:00Z on D+1) caps at yesterday
    UTC; session instruments cap at today's ET date once the session
    has settled (17:00 ET buffer), otherwise at yesterday ET — a cap
    can only reject a bar, never accept an unfinished one."""
    if sym == "ETH":
        return _dt.datetime.now(_dt.timezone.utc).date() \
            - _dt.timedelta(days=1)
    et = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=-4)))
    if et.hour >= 17:
        return et.date()
    return et.date() - _dt.timedelta(days=1)


def fetch_bars_yahoo(symbol: str, start: str | None = None,
                     end: str | None = None) -> list[dict]:
    """Fetch daily bars from Yahoo (v8 chart API). Oldest-first.

    For the YAHOO_SYMBOL instruments (and any symbol Yahoo carries
    under its own ticker, e.g. DIA). curl subprocess with hard
    timeouts, same discipline as the Nasdaq path; the symbol is
    translated through YAHOO_SYMBOL first. Bars are keyed by the UTC
    date of each timestamp — the convention the daily maintainer's
    Yahoo fallback already uses.

    Completed sessions only (Investments #2357): the effective end is
    capped at _yahoo_completed_cap(symbol) regardless of the caller's
    end, the request window never extends past that cap, and any bar
    dated after it is dropped — future-dated and in-progress bars are
    rejected here, at the one shared fetch path, not per caller.
    """
    import urllib.parse as _up

    sym = symbol.upper()
    ysym = YAHOO_SYMBOL.get(sym, sym)
    t0 = _dt.date.fromisoformat(start) if start else (
        _dt.date.today() - _dt.timedelta(days=400))
    t1 = _dt.date.fromisoformat(end) if end else _dt.date.today()
    cap = _yahoo_completed_cap(sym)
    if t1 > cap:
        t1 = cap
    p1 = int(_dt.datetime.combine(t0 - _dt.timedelta(days=1),
                                  _dt.time.min,
                                  tzinfo=_dt.timezone.utc).timestamp())
    p2 = int(_dt.datetime.combine(t1 + _dt.timedelta(days=1),
                                  _dt.time.min,
                                  tzinfo=_dt.timezone.utc).timestamp())
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{_up.quote(ysym, safe='-._')}"
           f"?period1={p1}&period2={p2}&interval=1d")
    for attempt in range(3):
        try:
            out = _sp.run(
                ["curl", "-s", "--max-time", "30", "-H",
                 "User-Agent: Mozilla/5.0",
                 url.replace("query1", "query1" if attempt % 2 == 0
                             else "query2")],
                capture_output=True, text=True, timeout=45)
            res = _json.loads(out.stdout)["chart"]["result"][0]
            q = res["indicators"]["quote"][0]
            bars = []
            for i, t in enumerate(res["timestamp"]):
                c = q["close"][i]
                if c is None:
                    continue
                o, h, l = q["open"][i], q["high"][i], q["low"][i]
                if None in (o, h, l):
                    continue
                v = q["volume"][i] if "volume" in q else 0
                bars.append({
                    "date": _dt.datetime.fromtimestamp(
                        t, _dt.timezone.utc).strftime("%Y-%m-%d"),
                    "open": float(o), "high": float(h), "low": float(l),
                    "close": float(c), "volume": int(v) if v else 0,
                })
            bars = [b for b in bars
                    if (not start or b["date"] >= start)
                    and b["date"] <= t1.isoformat()]
            return sorted(bars, key=lambda b: b["date"])
        except Exception:
            _time.sleep(1 + attempt)
    return []
