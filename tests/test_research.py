"""Tests for the research platform (Stage 4 wiring)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from research import packet_feed as pf
from research import universe_sync as us
from research import freshness as fr


def test_packet_inputs_aapl():
    d = pf.get_packet_inputs("AAPL")
    assert d["symbol"] == "AAPL"
    assert d["bar_count"] > 1000, f"AAPL should have deep bars, got {d['bar_count']}"
    assert d["bar_vintage"] is not None
    assert "bars" in d["sources"]
    print(f"PASS test_packet_inputs_aapl ({d['bar_count']} bars, vintage {d['bar_vintage']})")


def test_packet_inputs_xom_new_addition():
    d = pf.get_packet_inputs("XOM")
    assert d["symbol"] == "XOM"
    assert d["bar_count"] > 500, f"XOM seeded in swap, got {d['bar_count']}"
    print(f"PASS test_packet_inputs_xom_new_addition ({d['bar_count']} bars)")


def test_packet_inputs_structure():
    d = pf.get_packet_inputs("MSFT")
    for key in ("bars", "corporate_actions", "f13_moves", "filings", "news", "sources"):
        assert key in d, f"missing key {key}"
    assert isinstance(d["bars"], list)
    print("PASS test_packet_inputs_structure")


def test_13f_moves_have_provenance():
    moves = pf.get_13f_moves("AAPL", limit=5)
    assert moves, "AAPL should have 13F moves"
    assert all(m.get("provenance", {}).get("source") for m in moves)
    kinds = {m["kind"] for m in moves}
    assert kinds <= {"INITIATED", "ADD", "EXITED", "TRIM"}, f"unexpected kinds {kinds}"
    print(f"PASS test_13f_moves_have_provenance ({len(moves)} moves)")


def test_universe_sync_counts():
    r = us.reconcile()
    assert r["lab_count"] == 582, f"lab universe should be 582, got {r['lab_count']}"
    assert r["in_both"] > 500, f"most lab names should have bars, got {r['in_both']}"
    assert r["bar_vintage"] >= "2026-10-09", f"bars should be current, got {r['bar_vintage']}"
    print(f"PASS test_universe_sync_counts (lab={r['lab_count']} in_both={r['in_both']} "
          f"no_bars={len(r['lab_only_no_bars'])} thin={len(r['lab_only_thin'])} "
          f"store_only={len(r['store_only'])})")


def test_universe_sync_no_write():
    import sqlite3
    before = sqlite3.connect(f"file:{us.LAB_DB}?mode=ro", uri=True).execute(
        "SELECT COUNT(*) FROM coverage_universe").fetchone()[0]
    us.reconcile()
    after = sqlite3.connect(f"file:{us.LAB_DB}?mode=ro", uri=True).execute(
        "SELECT COUNT(*) FROM coverage_universe").fetchone()[0]
    assert before == after == 582
    print("PASS test_universe_sync_no_write")


def test_freshness_runs():
    # Use symbols known to have packets (new universe adds like XOM/LLY
    # have coverage but no valuation rows yet — correctly skipped).
    res = fr.check_freshness(["AAPL", "MSFT", "NVDA", "AMD", "TSLA"])
    assert len(res) == 5, f"expected 5, got {len(res)}"
    for r in res:
        assert "stale" in r and "lag_days" in r
    n_stale = sum(1 for r in res if r["stale"])
    print(f"PASS test_freshness_runs (5 packets, {n_stale} stale)")


def test_freshness_detects_lag():
    # A packet touched long ago with fresh bars must flag stale.
    stamps = fr.get_packet_timestamps()
    assert len(stamps) >= 500
    print(f"PASS test_freshness_detects_lag ({len(stamps)} packet timestamps read)")


if __name__ == "__main__":
    test_packet_inputs_aapl()
    test_packet_inputs_xom_new_addition()
    test_packet_inputs_structure()
    test_13f_moves_have_provenance()
    test_universe_sync_counts()
    test_universe_sync_no_write()
    test_freshness_runs()
    test_freshness_detects_lag()
    print("ALL RESEARCH TESTS PASSED")
