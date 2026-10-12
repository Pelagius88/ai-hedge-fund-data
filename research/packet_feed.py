"""Packet feed: read adapter from the canonical store to the Valuation Lab.

The canonical store is the source of truth. The Lab reads from it, never the
reverse. Every function here is read-only against the store.

Entry point: get_packet_inputs(symbol) -> dict with bars, corporate actions,
13F moves, filings, and news for one symbol, each carrying its provenance.
"""
from __future__ import annotations
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from store.canonical import CanonicalStore

_store: CanonicalStore | None = None


def _store_instance() -> CanonicalStore:
    global _store
    if _store is None:
        _store = CanonicalStore()
    return _store


def get_bars(symbol: str, limit: int | None = None) -> list[dict]:
    """Daily bars for symbol, oldest first. Uses current() so superseded
    records (splits, corrections) are excluded."""
    recs = _store_instance().current("bars", {"symbol": symbol.upper()})
    recs.sort(key=lambda r: r["date"])
    if limit:
        recs = recs[-limit:]
    return recs


def get_corporate_actions(symbol: str) -> list[dict]:
    """Corporate actions (splits, dividends, mergers, spinoffs) for symbol.
    Includes detected, confirmed, and rejected — callers filter by status."""
    recs = _store_instance().current("corporate_actions", {"symbol": symbol.upper()})
    recs.sort(key=lambda r: r["date"])
    return recs


def get_13f_moves(symbol: str, limit: int = 20) -> list[dict]:
    """Recent 13F moves (INITIATED/ADD/EXITED/TRIM by tracked funds) where
    the move's ticker matches the symbol. Newest quarter first."""
    recs = _store_instance().current("thirteen_f_moves", {"ticker": symbol.upper()})
    recs.sort(key=lambda r: (r.get("quarter", ""), r.get("report_date", "")), reverse=True)
    return recs[:limit] if limit else recs


def get_filings(symbol: str, limit: int = 10) -> list[dict]:
    """SEC filings for the symbol. Links via symbol_master CIK.

    HONEST LIMITATION (2026-10-11): symbol_master is unpopulated and the
    filings table holds ~10 records. The Lab's own SEC sweep lives outside
    the canonical store. This returns what's in the store — currently
    near-empty — and says so, rather than pretending coverage exists.
    """
    master = _store_instance().current("symbol_master", {"symbol": symbol.upper()})
    if not master:
        return []
    cik = master[0].get("cik")
    if not cik:
        return []
    recs = _store_instance().current("filings", {"cik": cik})
    recs.sort(key=lambda r: r.get("filed_at", ""), reverse=True)
    return recs[:limit] if limit else recs


def get_news(symbol: str, limit: int = 10) -> list[dict]:
    """News items for the symbol, newest first.

    HONEST LIMITATION (2026-10-11): the news table holds ~1 record. The
    Lab's news crawl lives outside the canonical store. Returns what's
    in the store.
    """
    recs = _store_instance().current("news", {"symbol": symbol.upper()})
    recs.sort(key=lambda r: r.get("published_at", ""), reverse=True)
    return recs[:limit] if limit else recs


def _vintage(recs: list[dict], date_key: str) -> str | None:
    """Latest date in a record list, or None if empty."""
    if not recs:
        return None
    return max(r.get(date_key, "") for r in recs) or None


def get_packet_inputs(symbol: str) -> dict:
    """Everything the canonical store holds for one symbol, in one dict.

    Returns:
        {
            "symbol": str,
            "bars": [...], "bar_count": int, "bar_vintage": "YYYY-MM-DD" | None,
            "corporate_actions": [...],
            "f13_moves": [...], "f13_vintage": str | None,
            "filings": [...], "news": [...],
            "sources": {table: provenance_source},  # where each input came from
        }
    """
    sym = symbol.upper()
    bars = get_bars(sym)
    actions = get_corporate_actions(sym)
    moves = get_13f_moves(sym)
    filings = get_filings(sym)
    news = get_news(sym)

    sources: dict[str, str] = {}
    for table, recs in (("bars", bars), ("corporate_actions", actions),
                        ("thirteen_f_moves", moves), ("filings", filings),
                        ("news", news)):
        prov_sources = {r.get("provenance", {}).get("source") for r in recs
                        if r.get("provenance", {}).get("source")}
        if prov_sources:
            sources[table] = ",".join(sorted(prov_sources))

    return {
        "symbol": sym,
        "bars": bars,
        "bar_count": len(bars),
        "bar_vintage": _vintage(bars, "date"),
        "corporate_actions": actions,
        "f13_moves": moves,
        "f13_vintage": _vintage(moves, "report_date"),
        "filings": filings,
        "news": news,
        "sources": sources,
    }
