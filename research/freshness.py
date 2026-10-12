"""Freshness: which Lab packets are stale against the canonical store.

A packet is stale when canonical data for its symbol is newer than the
packet's last update. Read-only on the Lab DB; reads the store via the
packet feed.

Note: the Lab's 48h-touch updates packets on evidence review, so a "stale"
flag here means the underlying data moved — it's input to the review, not
a verdict.
"""
from __future__ import annotations
import os
import sqlite3
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from research.packet_feed import get_bars, get_corporate_actions, get_13f_moves

LAB_DB = os.path.expanduser("~/workspace/ts-spaces/valuation-dashboard/app.db")


def get_packet_timestamps(db_path: str = LAB_DB) -> dict[str, int]:
    """{symbol: updated_at_ms} from the Lab's valuations. Read-only."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT symbol, updated_at FROM valuations").fetchall()
    finally:
        con.close()
    return {r[0]: r[1] for r in rows}


def _date_to_ms(date_str: str) -> int | None:
    """YYYY-MM-DD (or ISO prefix) -> epoch ms. None on parse failure."""
    if not date_str:
        return None
    try:
        dt = datetime.fromisoformat(str(date_str)[:10])
        dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def get_data_vintage_ms(symbol: str) -> dict:
    """Latest canonical data timestamps for a symbol, as epoch ms.

    Returns {"bars_ms": int|None, "corp_actions_ms": int|None,
             "f13_ms": int|None, "max_ms": int|None}.
    """
    bars = get_bars(symbol)
    actions = get_corporate_actions(symbol)
    moves = get_13f_moves(symbol, limit=0)

    bars_ms = _date_to_ms(max((b["date"] for b in bars), default=""))
    ca_ms = _date_to_ms(max((a["date"] for a in actions), default=""))
    f13_ms = _date_to_ms(max((m.get("report_date", "") for m in moves), default=""))

    vals = [v for v in (bars_ms, ca_ms, f13_ms) if v]
    return {
        "bars_ms": bars_ms,
        "corp_actions_ms": ca_ms,
        "f13_ms": f13_ms,
        "max_ms": max(vals) if vals else None,
    }


def check_freshness(symbols: list[str] | None = None,
                    db_path: str = LAB_DB) -> list[dict]:
    """For each packet, compare canonical data vintage vs packet updated_at.

    Returns a list of {"symbol", "packet_updated_ms", "data_max_ms",
    "stale": bool, "lag_days": float|None, "newest_source": str|None},
    sorted stale-first. lag_days = how far behind the packet is.
    """
    stamps = get_packet_timestamps(db_path)
    targets = symbols if symbols else sorted(stamps)
    out = []
    for sym in targets:
        pkt_ms = stamps.get(sym)
        if pkt_ms is None:
            continue
        vin = get_data_vintage_ms(sym)
        data_ms = vin["max_ms"]
        stale = bool(data_ms and pkt_ms and data_ms > pkt_ms)
        lag = round((data_ms - pkt_ms) / 86400000, 1) if stale else 0.0
        newest = None
        if data_ms:
            for key, label in (("bars_ms", "bars"),
                               ("corp_actions_ms", "corporate_actions"),
                               ("f13_ms", "13f_moves")):
                if vin[key] == data_ms:
                    newest = label
                    break
        out.append({
            "symbol": sym,
            "packet_updated_ms": pkt_ms,
            "data_max_ms": data_ms,
            "stale": stale,
            "lag_days": lag,
            "newest_source": newest,
        })
    out.sort(key=lambda r: (not r["stale"], -(r["lag_days"] or 0)))
    return out
