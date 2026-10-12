"""Universe sync: reconcile the Lab's coverage universe with the canonical store.

Read-only on both sides. Never writes to coverage_universe, never writes to
the store. Reports the gaps; something else decides what to do about them.
"""
from __future__ import annotations
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from store.canonical import CanonicalStore

LAB_DB = os.path.expanduser("~/workspace/ts-spaces/valuation-dashboard/app.db")


def get_lab_universe(db_path: str = LAB_DB) -> set[str]:
    """Symbols in the Lab's coverage_universe. Read-only connection."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT symbol FROM coverage_universe").fetchall()
    finally:
        con.close()
    return {r[0] for r in rows}


def get_store_bar_stats(root: str | None = None) -> dict[str, dict]:
    """One streaming pass over the bars tables: symbol -> {count, max_date}.

    Uses raw reads (not current()) for speed — superseded records are rare
    in bars and don't affect the symbol-presence question this answers.
    """
    store = CanonicalStore(root) if root else CanonicalStore()
    tdir = os.path.join(store.root, "bars")
    stats: dict[str, dict] = {}
    if not os.path.isdir(tdir):
        return stats
    for fn in sorted(os.listdir(tdir)):
        if not fn.endswith(".jsonl"):
            continue
        with open(os.path.join(tdir, fn)) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                sym = rec.get("symbol")
                if not sym:
                    continue
                d = rec.get("date", "")
                st = stats.setdefault(sym, {"count": 0, "max_date": ""})
                st["count"] += 1
                if d > st["max_date"]:
                    st["max_date"] = d
    return stats


def reconcile(db_path: str = LAB_DB, min_bars: int = 250) -> dict:
    """Compare the Lab universe against canonical bar coverage.

    min_bars: a symbol counts as "covered" with at least this many bars
    (~1 year of daily bars). Below that it's flagged thin.

    Returns:
        {
            "lab_count": int, "store_symbol_count": int,
            "in_both": int,               # in lab universe AND has bars
            "lab_only_no_bars": [symbols],# in lab, zero bars in store
            "lab_only_thin": [symbols],   # in lab, < min_bars
            "store_only": [symbols],      # bars in store, not in lab universe
            "bar_vintage": "YYYY-MM-DD",  # latest bar date across store
        }
    """
    lab = get_lab_universe(db_path)
    stats = get_store_bar_stats()
    store_syms = set(stats)

    lab_only_no_bars = sorted(s for s in lab if s not in store_syms)
    lab_only_thin = sorted(
        s for s in lab
        if s in store_syms and stats[s]["count"] < min_bars
    )
    store_only = sorted(store_syms - lab)
    in_both = len(lab & store_syms) - len(lab_only_thin)

    vintage = max((st["max_date"] for st in stats.values()), default="")

    return {
        "lab_count": len(lab),
        "store_symbol_count": len(store_syms),
        "in_both": in_both,
        "lab_only_no_bars": lab_only_no_bars,
        "lab_only_thin": lab_only_thin,
        "store_only": store_only,
        "bar_vintage": vintage,
    }
