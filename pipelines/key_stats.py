"""Key statistics population for the console detail view (Delta #96 Part B).

Computes, for every name in the console's coverage_universe:
  week_52_high / week_52_low  - trailing 252 sessions, intraday extremes,
                                bars store (raw traded OHLC).
  average_volume              - trailing 63 sessions mean daily volume,
                                bars store.
  beta                        - trailing 252 sessions daily-return
                                regression vs SPY, bars store (>=60 paired
                                returns required, else null).
  shares_outstanding          - SEC EDGAR companyfacts,
                                dei:EntityCommonStockSharesOutstanding
                                (latest cover value; us-gaap
                                CommonStockSharesOutstanding fallback).
  market_cap                  - shares_outstanding x latest bars close
                                (computed; both inputs named above).
  close_observations          - bars store bar count for the symbol.
  close_span_days             - calendar days, first to last stored bar.

Output: _store/key_stats.json (full staged record, per-field sources and
per-name exceptions). With --apply, every field that has a column in the
console's quote_snapshots table is upserted into app.db (week_52_high/
low micros, beta, market_cap — plus, since migration 0014 landed
2026-10-20, average_volume, shares_outstanding, close_observations,
close_span_days):
  - existing row: only the stat columns are written, and only where
    the computed value is non-null (a provider value is never nulled
    out by a computation gap); fetched_at and all quote fields are
    left untouched.
  - missing row: inserted with price = latest bars close, provider
    as-of = last bar date, fetched_at = last bar date's close
    timestamp, sources_json naming this machinery.

EDGAR access uses the declared-contact User-Agent (a bare UA gets 403)
and curl subprocesses (urllib hangs through the local proxy). Company
facts responses are cached under _store/companyfacts/ for 20h.
"""
from __future__ import annotations

import json
import math
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "_store"
BARS_DIR = STORE / "bars"
FACTS_CACHE = STORE / "companyfacts"
OUT_PATH = STORE / "key_stats.json"
CONSOLE_DB = Path.home() / "workspace/ts-spaces/mica-console/app.db"
EDGAR_UA = ("ValuationLab-SecSweep/1.0 (daily research monitoring; "
            "contact: research-ops@example.com)")
ET = ZoneInfo("America/New_York")
W52 = 252
AVG_VOL_N = 63
BETA_MIN_PAIRS = 60
FACTS_TTL_H = 20


def load_universe() -> tuple[list[str], dict[str, str]]:
    db = sqlite3.connect(f"file:{CONSOLE_DB}?mode=ro", uri=True)
    symbols = [r[0] for r in db.execute(
        "SELECT symbol FROM coverage_universe ORDER BY symbol")]
    names = {}
    for sym, name in db.execute("SELECT symbol, name FROM universe_quotes"):
        names[sym] = name
    for sym, name in db.execute("SELECT symbol, name FROM quote_snapshots"):
        names.setdefault(sym, name)
    db.close()
    return symbols, names


def load_bars(wanted: set[str]) -> dict[str, list[dict]]:
    series: dict[str, list[dict]] = {s: [] for s in wanted}
    for f in sorted(BARS_DIR.glob("*.jsonl")):
        with open(f) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                sym = r.get("symbol")
                if sym in wanted:
                    series[sym].append(r)
    for sym in series:
        series[sym].sort(key=lambda r: r["date"])
    return series


def compute_bars_stats(series, spy_series):
    spy_ret = {}
    closes = [r["close"] for r in spy_series]
    dates = [r["date"] for r in spy_series]
    for i in range(1, len(spy_series)):
        if closes[i - 1]:
            spy_ret[dates[i]] = closes[i] / closes[i - 1] - 1.0
    out = {}
    for sym, rows in series.items():
        if not rows:
            out[sym] = None
            continue
        last = rows[-1]
        win = rows[-W52:]
        highs = [r["high"] for r in win if r.get("high") is not None]
        lows = [r["low"] for r in win if r.get("low") is not None]
        vols = [r["volume"] for r in rows[-AVG_VOL_N:]
                if r.get("volume") is not None]
        # beta: paired daily returns vs SPY over the trailing window
        win_dates = [r["date"] for r in win]
        cmap = {r["date"]: r["close"] for r in rows}
        pairs = []
        for i in range(1, len(win_dates)):
            d0, d1 = win_dates[i - 1], win_dates[i]
            if d1 in spy_ret and cmap.get(d0):
                pairs.append((cmap[d1] / cmap[d0] - 1.0, spy_ret[d1]))
        beta = None
        if len(pairs) >= BETA_MIN_PAIRS:
            n = len(pairs)
            mx = sum(p[1] for p in pairs) / n
            my = sum(p[0] for p in pairs) / n
            cov = sum((p[0] - my) * (p[1] - mx) for p in pairs) / n
            var = sum((p[1] - mx) ** 2 for p in pairs) / n
            if var > 0:
                beta = round(cov / var, 4)
        out[sym] = {
            "last_close": last["close"],
            "last_bar_date": last["date"],
            "last_high": last.get("high"),
            "last_low": last.get("low"),
            "week_52_high": max(highs) if highs else None,
            "week_52_low": min(lows) if lows else None,
            "window_sessions": len(win),
            "average_volume": (sum(vols) / len(vols)) if vols else None,
            "avg_vol_sessions": len(vols),
            "beta": beta,
            "beta_pairs": len(pairs),
            "close_observations": len(rows),
            "close_span_days": (
                datetime.fromisoformat(last["date"]).date()
                - datetime.fromisoformat(rows[0]["date"]).date()).days,
            "first_bar_date": rows[0]["date"],
        }
    return out


def curl_json(url: str, ua: str, timeout: int = 30):
    out = subprocess.run(
        ["curl", "-s", "--max-time", str(timeout), "-H",
         f"User-Agent: {ua}", url],
        capture_output=True, text=True, timeout=timeout + 15)
    try:
        return json.loads(out.stdout or "")
    except Exception:
        return None


def load_cik_map() -> dict[str, str]:
    FACTS_CACHE.mkdir(parents=True, exist_ok=True)
    cache = FACTS_CACHE / "company_tickers.json"
    if cache.exists() and (time.time() - cache.stat().st_mtime
                            < FACTS_TTL_H * 3600):
        d = json.loads(cache.read_text())
    else:
        d = curl_json("https://www.sec.gov/files/company_tickers.json",
                      EDGAR_UA)
        if d:
            cache.write_text(json.dumps(d))
    if not d:
        return {}
    return {v["ticker"]: str(v["cik_str"]).zfill(10) for v in d.values()}


def fetch_facts(cik: str) -> dict | None:
    cache = FACTS_CACHE / f"CIK{cik}.json"
    if cache.exists() and (time.time() - cache.stat().st_mtime
                            < FACTS_TTL_H * 3600):
        try:
            return json.loads(cache.read_text())
        except Exception:
            pass
    d = curl_json(f"https://data.sec.gov/api/xbrl/companyfacts/"
                  f"CIK{cik}.json", EDGAR_UA)
    if d:
        cache.write_text(json.dumps(d))
    return d


def extract_shares(facts: dict) -> dict | None:
    """Latest cover shares outstanding. Returns dict with val, end,
    form, concept, classes (count of distinct values at the latest end
    date), summed (True when multiple class values were summed)."""
    if not facts:
        return None
    f = facts.get("facts", {})
    for taxonomy, concept in (("dei", "EntityCommonStockSharesOutstanding"),
                              ("us-gaap", "CommonStockSharesOutstanding")):
        node = (f.get(taxonomy) or {}).get(concept) or {}
        units = node.get("units", {}).get("shares") or []
        if not units:
            continue
        latest_end = max(u.get("end", "") for u in units)
        at_end = [u for u in units if u.get("end") == latest_end]
        vals = sorted({u["val"] for u in at_end if u.get("val")})
        if not vals:
            continue
        picked = at_end[0]
        if len(vals) == 1:
            return {"val": vals[0], "end": latest_end,
                    "form": picked.get("form"), "concept": concept,
                    "classes": 1, "summed": False,
                    "class_vals": vals}
        ratio = vals[-1] / vals[0] if vals[0] else math.inf
        if ratio > 100:
            # class-mixed cover (e.g. Berkshire A/B): raw sum is wrong;
            # leave unresolved rather than publish a false figure.
            return {"val": None, "end": latest_end,
                    "form": picked.get("form"), "concept": concept,
                    "classes": len(vals), "summed": False,
                    "class_vals": vals, "unresolved": "class-mixed"}
        return {"val": sum(vals), "end": latest_end,
                "form": picked.get("form"), "concept": concept,
                "classes": len(vals), "summed": True,
                "class_vals": vals}
    return None


def build_records() -> dict:
    symbols, names = load_universe()
    wanted = set(symbols) | {"SPY"}
    series = load_bars(wanted)
    bars_stats = compute_bars_stats(series, series.get("SPY", []))
    cik_map = load_cik_map()
    records, exceptions = {}, []
    for sym in symbols:
        bs = bars_stats.get(sym)
        rec = {"symbol": sym, "name": names.get(sym),
               "sources": {
                   "week_52_range": "bars store trailing-252-session "
                                    "intraday high/low",
                   "average_volume": "bars store trailing-63-session "
                                     "mean daily volume",
                   "beta": "bars store trailing-252-session daily-return "
                           "regression vs SPY",
                   "shares_outstanding": "SEC EDGAR companyfacts "
                                         "dei:EntityCommonStockShares"
                                         "Outstanding (latest cover)",
                   "market_cap": "computed: shares_outstanding x "
                                 "latest bars close",
                   "observed_closes": "bars store series count and "
                                      "calendar span",
               }}
        if bs is None:
            exceptions.append({"symbol": sym, "field": "bars",
                               "reason": "no bars in store"})
            records[sym] = rec
            continue
        rec.update(bs)
        cik = cik_map.get(sym)
        shares = None
        if not cik:
            exceptions.append({"symbol": sym, "field": "shares_outstanding",
                               "reason": "no CIK in SEC ticker map "
                                         "(ETF or non-filer listing)"})
        else:
            facts = fetch_facts(cik)
            time.sleep(0.15)
            if not facts:
                exceptions.append({"symbol": sym,
                                   "field": "shares_outstanding",
                                   "reason": "EDGAR companyfacts fetch "
                                             "failed"})
            else:
                sh = extract_shares(facts)
                if sh is None:
                    exceptions.append({"symbol": sym,
                                       "field": "shares_outstanding",
                                       "reason": "no shares-outstanding "
                                                 "concept in EDGAR facts",
                                       "entity": facts.get("entityName")})
                elif sh.get("unresolved"):
                    exceptions.append({"symbol": sym,
                                       "field": "shares_outstanding",
                                       "reason": "multi-class cover with "
                                                 "class-mixed magnitudes; "
                                                 "raw sum would be wrong",
                                       "entity": facts.get("entityName"),
                                       "class_vals": sh["class_vals"],
                                       "end": sh["end"]})
                else:
                    shares = sh
                    rec["shares_outstanding"] = sh["val"]
                    rec["shares_as_of"] = sh["end"]
                    rec["shares_form"] = sh["form"]
                    rec["shares_concept"] = sh["concept"]
                    rec["shares_classes"] = sh["classes"]
                    rec["shares_summed"] = sh["summed"]
                    rec["edgar_entity"] = facts.get("entityName")
        if shares and shares.get("val") and bs["last_close"]:
            rec["market_cap"] = int(round(shares["val"]
                                          * bs["last_close"]))
        elif "shares_outstanding" in rec:
            exceptions.append({"symbol": sym, "field": "market_cap",
                               "reason": "shares present but no bars "
                                         "close to price against"})
        if bs["beta"] is None:
            exceptions.append({"symbol": sym, "field": "beta",
                               "reason": "fewer than %d paired returns "
                                         "vs SPY (%d)"
                                         % (BETA_MIN_PAIRS,
                                            bs["beta_pairs"])})
        if bs["window_sessions"] < W52:
            rec["window_short"] = True
        records[sym] = rec
    return {"generated_at": datetime.now(ET).isoformat(timespec="seconds"),
            "universe_count": len(symbols),
            "bar_as_of": max((r["last_bar_date"] for r in records.values()
                              if r.get("last_bar_date")), default=None),
            "records": records, "exceptions": exceptions}


def apply_to_db(staged: dict) -> dict:
    recs = staged["records"]
    db = sqlite3.connect(str(CONSOLE_DB))
    db.execute("PRAGMA journal_mode=WAL")
    existing = {r[0] for r in db.execute(
        "SELECT symbol FROM quote_snapshots")}
    now_ms = int(time.time() * 1000)
    updated = inserted = 0
    src_entry = json.dumps([{
        "title": "Mica market-data machinery: bars store (Nasdaq/Yahoo "
                 "OHLC) + SEC EDGAR companyfacts",
        "url": None}])
    for sym, rec in recs.items():
        hi = rec.get("week_52_high")
        lo = rec.get("week_52_low")
        hi_m = int(round(hi * 1_000_000)) if hi is not None else None
        lo_m = int(round(lo * 1_000_000)) if lo is not None else None
        beta = rec.get("beta")
        mcap = rec.get("market_cap")
        if sym in existing:
            sets, vals = [], []
            if hi_m is not None:
                sets.append("week_52_high_micros=?")
                vals.append(hi_m)
            if lo_m is not None:
                sets.append("week_52_low_micros=?")
                vals.append(lo_m)
            if beta is not None:
                sets.append("beta=?")
                vals.append(beta)
            if mcap is not None:
                sets.append("market_cap=?")
                vals.append(mcap)
            for col, key in (("average_volume", "average_volume"),
                             ("shares_outstanding", "shares_outstanding"),
                             ("close_observations", "close_observations"),
                             ("close_span_days", "close_span_days")):
                if rec.get(key) is not None:
                    sets.append("%s=?" % col)
                    vals.append(rec[key])
            if sets:
                db.execute("UPDATE quote_snapshots SET %s WHERE symbol=?"
                           % ", ".join(sets), vals + [sym])
                updated += 1
        else:
            if rec.get("last_close") is None:
                continue
            bar_date = rec["last_bar_date"]
            close_dt = datetime.fromisoformat(bar_date).replace(
                tzinfo=ET).astimezone(timezone.utc)
            fetched_ms = int(close_dt.timestamp() * 1000)
            price_m = int(round(rec["last_close"] * 1_000_000))
            hi_d = rec.get("last_high")
            lo_d = rec.get("last_low")
            db.execute(
                "INSERT INTO quote_snapshots (symbol, name, price_micros,"
                " currency, change_micros, change_percent, high_micros,"
                " low_micros, week_52_high_micros, week_52_low_micros,"
                " beta, market_cap, market_status, provider_as_of,"
                " history_json, sources_json, fetched_at, average_volume,"
                " shares_outstanding, close_observations, close_span_days)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sym, rec.get("name") or sym, price_m, "USD", None, None,
                 int(round(hi_d * 1_000_000)) if hi_d is not None else None,
                 int(round(lo_d * 1_000_000)) if lo_d is not None else None,
                 hi_m, lo_m, beta, mcap, None, bar_date, "[]", src_entry,
                 fetched_ms, rec.get("average_volume"),
                 rec.get("shares_outstanding"),
                 rec.get("close_observations"),
                 rec.get("close_span_days")))
            inserted += 1
    db.commit()
    total = db.execute("SELECT COUNT(*) FROM quote_snapshots").fetchone()[0]
    db.close()
    return {"updated": updated, "inserted": inserted,
            "quote_snapshots_total": total, "applied_at_ms": now_ms}


def census(staged: dict) -> dict:
    recs = staged["records"]
    fields = ["week_52_high", "average_volume", "beta",
              "shares_outstanding", "market_cap", "close_observations"]
    counts = {f: sum(1 for r in recs.values() if r.get(f) is not None)
              for f in fields}
    counts["universe"] = staged["universe_count"]
    return counts


def main() -> int:
    staged = build_records()
    OUT_PATH.write_text(json.dumps(staged, indent=1, sort_keys=True))
    print("staged:", OUT_PATH)
    print("census:", json.dumps(census(staged)))
    print("exceptions:", len(staged["exceptions"]))
    for e in staged["exceptions"]:
        print("  EXC", e["symbol"], e["field"], "-", e["reason"])
    if "--apply" in sys.argv:
        print("apply:", json.dumps(apply_to_db(staged)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
