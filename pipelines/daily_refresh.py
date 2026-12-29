"""Daily refresh: the full daily cycle in one idempotent, resumable script.

Steps, in order:
  1. Fetch the last ~10 days of bars for every universe symbol (idempotent —
     append_bars skips dates already in the store), end-capped at the
     target session so a partial intraday bar can never land.
  2. Run split detection on the fresh bars (corporate_actions table).
  3. Run staleness checks and page on critical breaches.
  4. Backfill any new gaps (resumable via the backfill state file).
  5. Completion self-check (full-universe runs only): count the target
     session's bars in the store vs the universe; retry the missing symbols
     once (Nasdaq); any symbol STILL missing the target session then gets
     one Yahoo fallback fetch — Nasdaq's API lags publishing the current
     session some evenings (2026-10-13 and 2026-10-14 both needed a manual
     Yahoo backfill driver before this was automated). Report any
     remaining shortfall by name.

Universe: the mica-console `coverage_universe` table UNION the bars store's
own latest-session symbol set (minus known test/proof symbols) UNION the
standing tape set (GLD, USO, SPY, QQQ, IWM, TLT, UUP, HYG — Technical's
cross-asset tape, added 2026-10-20 via backfill.coverage_universe()). The deleted
Valuation Lab DB is never read — that read crashed every run after
2026-10-12, and the maintainer was never scheduled, which is how the
2026-10-12 session went missing entirely.

Speed (rewritten 2026-10-13): the old run took ~100 min for ~611 symbols.
Two causes: 5 fetch workers, and append_bars re-scanning the whole 285MB
bars table (~24s) for EVERY symbol. Now: a bounded 24-worker fetch pool
(curl with hard timeouts, via pipelines.quotes) and ONE in-memory date
index built from the recent monthly partitions — appends check the index,
never the disk. A warm full run (everything already in the store) finishes
in a couple of minutes; a cold one is bounded by fetch latency alone.

Resumable: per-symbol completion is tracked in a state file keyed by the
TARGET session, so an interrupted run picks up where it left off and a
verification run over a past session never blocks tonight's run. Safe to
re-run any time — every write path is idempotent.

Usage:  python3 pipelines/daily_refresh.py [--date YYYY-MM-DD]
            [--symbols A,B,C] [--max-symbols N] [--workers N]
Exit codes: 0 = pass (including no-session), 1 = shortfall after retry,
2 = another refresh already running / fatal setup error.
"""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from zoneinfo import ZoneInfo

sys.path.insert(0, "/home/hatch/workspace/ai-hedge-fund-data")

from pipelines import backfill as bf
from pipelines.quotes import (YAHOO_SYMBOL, append_bars, detect_splits,
                              fetch_bars)
from pipelines.recovery import with_retries
from store.canonical import CanonicalStore
from store.schemas import Provenance
from monitors import staleness

ROOT = "/home/hatch/workspace/ai-hedge-fund-data"
STATE_PATH = os.path.join(ROOT, "_store", "daily_refresh_state.json")
LOG_PATH = os.path.join(ROOT, "_store", "daily_refresh_log.jsonl")
LOCK_PATH = os.path.join(ROOT, "_store", "daily_refresh.lock")

# Only the trailing window is fetched daily; history comes from backfill.
FETCH_WINDOW_DAYS = 10
WORKERS = 24
POLITENESS_S = 0.1

# Symbols whose target-date bar proves the session actually traded. Used to
# distinguish an unscheduled market closure (a pass — nothing to fetch)
# from a genuine shortfall.
BELLWETHERS = ("MSFT", "AAPL", "NVDA")

# Test/proof symbols that leaked into the store during development — never
# part of the maintainer universe (same pattern the backfill drivers used).
_OUT_OF_SCOPE = re.compile(r"^(TEST00\d|NVDA_PROOF\d*|T\d{7})$")

# Coverage formally declined per Chris 2026-10-13 ("drop GoPro and BTBT from
# everything"). Both sit outside console coverage but carry live bar series,
# so the latest-session union in maintainer_universe() would keep refreshing
# them daily forever without this explicit exclusion. Never refresh, never
# re-add without Chris reversing the drop.
_DROPPED_COVERAGE = frozenset({"GPRO", "BTBT"})

# The tape set (GLD, USO, SPY, QQQ, IWM, TLT, UUP, HYG — Technical's
# cross-asset tape, added 2026-10-20) is unioned into the maintenance scope
# in pipelines/backfill.py coverage_universe() — see _TAPE_SET there. None
# of the eight sits in console coverage and none carried a bar series, so
# neither maintainer-universe leg ever picked them up and Technical had no
# gold/oil history to state levels from (the gap Technical flagged
# 2026-10-20). History seeded 2026-10-20 back to the store epoch.

# Self-check failure threshold: missing more than this after one retry pass
# is a shortfall (a handful of halted/dead tickers is reported, not fatal).
SHORTFALL_MAX = 10
SHORTFALL_FRACTION = 0.02


def _et_today() -> datetime.date:
    return datetime.datetime.now(ZoneInfo("America/New_York")).date()


def resolve_target_date(requested: str | None = None) -> str:
    """The session this run is responsible for.

    Default: today (ET) if the NYSE traded, else the most recent trading
    day — so a holiday/weekend run verifies the last real session instead
    of failing against a date that has no bars by construction.
    """
    if requested:
        return requested
    d = _et_today()
    while not bf.is_trading_day(d):
        d -= datetime.timedelta(days=1)
    return d.isoformat()


def _load_state() -> dict:
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_state(state: dict) -> None:
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


def _log(entry: dict) -> None:
    entry = {"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
             **entry}
    with open(LOG_PATH, "a") as f:
        f.write(json.dumps(entry) + "\n")


def _prov() -> Provenance:
    return Provenance(
        source="nasdaq-bars",
        fetched_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        supersedes=None,
    )


def _yahoo_prov() -> Provenance:
    return Provenance(
        source="yahoo-bars",
        fetched_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        supersedes=None,
    )


# ------------------------------------------------------------- store index
def _recent_bars_files(n: int = 3) -> list[str]:
    """The n most recent monthly bars partitions (the fetch window plus the
    self-check only ever touch these)."""
    store = CanonicalStore()
    tdir = os.path.join(store.root, "bars")
    if not os.path.isdir(tdir):
        return []
    files = sorted(os.listdir(tdir))
    return [os.path.join(tdir, fn) for fn in files[-n:]]


def _build_index() -> dict[str, set[str]]:
    """One bounded scan: symbol -> set of bar dates in the recent partitions.

    This replaces a full-table scan per symbol (~24s each, ~285MB) — the
    single biggest cost in the old refresh. Unparseable lines (e.g. a
    partial final line from a concurrent append) are skipped.
    """
    index: dict[str, set[str]] = {}
    for path in _recent_bars_files():
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                s, d = r.get("symbol"), r.get("date")
                if s and d:
                    index.setdefault(s, set()).add(d)
    return index


def _target_presence(target: str) -> set[str]:
    """Symbols holding a bar for `target`, read fresh from its partition —
    the self-check grades the store on disk, not in-memory bookkeeping."""
    store = CanonicalStore()
    path = os.path.join(store.root, "bars", f"{target[:7]}.jsonl")
    present: set[str] = set()
    if not os.path.exists(path):
        return present
    with open(path) as f:
        for line in f:
            if f'\"date\": \"{target}\"' not in line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("date") == target and r.get("symbol"):
                present.add(r["symbol"])
    return present


def maintainer_universe(index: dict[str, set[str]]) -> list[str]:
    """Console coverage universe UNION the store's latest-session symbols.

    The union keeps names that still carry live bar series (rotation names,
    recently dropped coverage) being refreshed daily, while console names
    with no series yet (new coverage) get fetched from day one.
    """
    syms = set(bf.coverage_universe())
    if index:
        # "Latest-session set" = symbols with any bar within 10 days of the
        # newest date in the index. (Using only the single newest date
        # would shrink the set to whichever symbols happen to be written
        # already when a backfill/refresh is mid-flight.)
        latest = max(d for dates in index.values() for d in dates)
        cutoff = (datetime.date.fromisoformat(latest)
                  - datetime.timedelta(days=10)).isoformat()
        syms |= {s for s, dates in index.items()
                 if any(d >= cutoff for d in dates)}
    return sorted(s for s in syms
                  if s not in _DROPPED_COVERAGE and not _OUT_OF_SCOPE.match(s))


# ---------------------------------------------------------------- refresh
def refresh_one(symbol: str, window_start: str, target: str,
                seen: set[str], append_lock: threading.Lock) -> dict:
    """Refresh one symbol over [window_start, target]. Idempotent.

    `seen` is the run's shared in-memory date set for this symbol; appends
    are serialized under `append_lock` so the set stays exact.
    """
    t0 = time.time()
    bars = fetch_bars(symbol, start=window_start, end=target)
    if not bars:
        return {"symbol": symbol, "status": "no_data", "bars": 0,
                "splits": 0, "fetched_target": False,
                "elapsed": round(time.time() - t0, 1)}
    prov = _prov()
    with append_lock:
        new_ids = append_bars(symbol, bars, prov, _seen=seen)
        splits = detect_splits(symbol, bars, prov)
    return {"symbol": symbol, "status": "ok", "bars": len(new_ids),
            "splits": len(splits),
            "fetched_target": any(b["date"] == target for b in bars),
            "elapsed": round(time.time() - t0, 1)}


def _acquire_lock():
    """Non-blocking flock so two refreshes never interleave writes/state."""
    fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o664)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def run(symbols: list[str] | None = None, workers: int = WORKERS,
        max_symbols: int | None = None,
        target_date: str | None = None) -> dict:
    """Run the full daily cycle. Returns a summary dict."""
    t0 = time.time()
    lock_fd = _acquire_lock()
    if lock_fd is None:
        raise RuntimeError(
            "another daily_refresh run holds the lock — refusing to overlap")
    try:
        return _run_locked(symbols, workers, max_symbols, target_date, t0)
    finally:
        os.close(lock_fd)


def _run_locked(symbols, workers, max_symbols, target_date, t0) -> dict:
    target = resolve_target_date(target_date)
    window_start = (datetime.date.fromisoformat(target)
                    - datetime.timedelta(days=FETCH_WINDOW_DAYS)).isoformat()
    full_run = symbols is None

    index = _build_index()
    syms = sorted(symbols) if symbols else maintainer_universe(index)
    if max_symbols:
        syms = syms[:max_symbols]

    # State is keyed by the TARGET session: a verification run over a past
    # session can never mark tonight's session done (the old code keyed by
    # calendar day and would have done exactly that).
    state = _load_state()
    if state.get("run_date") != target:
        state = {"run_date": target, "done": {}, "started_at": _now_iso()}

    todo = [s for s in syms if s not in state.get("done", {})]
    _log({"event": "refresh_start", "run_date": target,
          "symbols": len(syms), "todo": len(todo)})
    print(f"[daily] target {target}: {len(todo)}/{len(syms)} symbols to "
          f"refresh (window {window_start}..{target})", flush=True)

    append_lock = threading.Lock()
    fetched_target: dict[str, bool] = {}

    def _work(sym: str) -> dict:
        # Per-symbol retry: 3 attempts, short backoff. A symbol that still
        # fails is recorded, not fatal — the run continues (isolation).
        try:
            result, attempts = with_retries(
                lambda: refresh_one(sym, window_start, target,
                                    index.setdefault(sym, set()),
                                    append_lock),
                attempts=3, base_delay=5,
                op_name=f"daily-refresh:{sym}")
            result["attempts"] = attempts
            return result
        except Exception as e:  # noqa: BLE001 — recorded, run continues
            return {"symbol": sym, "status": "failed", "error": str(e)[:200],
                    "bars": 0, "splits": 0, "fetched_target": False}

    ok = failed = new_bars = new_splits = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(_work, s): s for s in todo}
        for fut in as_completed(futures):
            r = fut.result()
            # Only settled states are marked done: a failed symbol stays
            # eligible for the next run instead of being skipped all day
            # (the old code marked failures done too). A symbol whose
            # fetch succeeded but contained NO target-session bar is
            # likewise NOT done for this session: the vendor may simply
            # not have published the bar yet (Nasdaq's historical API
            # lags the close), and marking it done would make the miss
            # permanent for the day — later runs skip done symbols
            # entirely (the 2026-10-13 failure: a 17:05 run fetched
            # bars only through 10-12, marked all 613 symbols done, and
            # every later run short-circuited to a false "no_session").
            if r["status"] == "no_data" or (
                    r["status"] == "ok" and r.get("fetched_target")):
                state.setdefault("done", {})[r["symbol"]] = r["status"]
            _save_state(state)  # crash-safe: progress persisted per symbol
            _log({"event": "symbol", **r})
            fetched_target[r["symbol"]] = bool(r.get("fetched_target"))
            if r["status"] == "ok":
                ok += 1
                new_bars += r["bars"]
                new_splits += r["splits"]
            elif r["status"] == "failed":
                failed += 1
            time.sleep(POLITENESS_S / workers)

    # Staleness sweep + paging.
    checks = staleness.check_all()
    paged = staleness.page_on_stale(checks)
    crit = [c for c in checks if c["status"] == "critical"]

    # Targeted runs (an explicit --symbols session cure) fill any symbol
    # still missing the target session from the governed Yahoo fallback
    # directly — the self-check that owns this fallback is full-run only,
    # and a targeted run must never pay the full-universe gap sweep below
    # (Fire 470, 2026-11-03: the 20-symbol fetch finished in ~14s, then
    # backfill_all consumed the run's whole 1500s budget and zero bars
    # landed; Nasdaq had not published the session at all that evening).
    if not full_run:
        _present = _target_presence(target)
        _missing = [s for s in syms if s not in _present]
        if _missing:
            filled = _yahoo_fallback(_missing, target, index, append_lock)
            print(f"[daily] targeted cure: Yahoo fallback filled {filled} "
                  f"of {len(_missing)} missing target-session bars",
                  flush=True)

    # Gap backfill (resumable on its own state file). Full runs only: the
    # sweep's cost scales with the whole store, not with a targeted cure's
    # symbol list.
    bf_result = (bf.backfill_all(resume=True) if full_run else
                 {"summary": "skipped — targeted run"})

    summary = {
        "run_date": target,
        "symbols": len(syms),
        "ok": ok,
        "failed": failed,
        "new_bars": new_bars,
        "new_splits": new_splits,
        "stale_critical": len(crit),
        "pages_issued": len(paged),
        "backfill": bf_result.get("summary", bf_result),
        "elapsed_s": round(time.time() - t0, 1),
    }

    # Completion self-check — full-universe runs only. Grades the store on
    # disk for the target session and retries whatever is missing, once.
    if full_run:
        summary["self_check"] = _self_check(
            syms, target, window_start, index, append_lock, fetched_target)
        summary["elapsed_s"] = round(time.time() - t0, 1)

    state["summary"] = summary
    state["finished_at"] = _now_iso()
    _save_state(state)
    _log({"event": "refresh_done", **summary})
    print(f"[daily] done: {ok} ok, {failed} failed, {new_bars} new bars, "
          f"{new_splits} splits, {len(paged)} pages, "
          f"{summary['elapsed_s']}s", flush=True)
    print(f"DAILY_REFRESH_RESULT {json.dumps(summary, default=str)}",
          flush=True)
    return summary


# ------------------------------------------- Yahoo fallback (last resort)
def _fetch_yahoo_bar(symbol: str, target: str,
                     prev_close: float | None) -> dict | None:
    """One Yahoo v8 daily bar for (symbol, target); None if unusable.

    The manual recovery drivers' pattern and sanity gate: OHLC must
    bracket the close, and the close must sit within 35% of the prior
    close — wrong-instrument data is rejected, never appended.
    """
    # Completed sessions only (Investments #2357, 2026-11-02): a target
    # after the last certainly-complete bar date for this instrument
    # can only ever be an in-progress or future-dated Yahoo bar —
    # reject it here instead of appending the stub.
    from pipelines.quotes import _yahoo_completed_cap
    if datetime.date.fromisoformat(target) > _yahoo_completed_cap(
            symbol.upper()):
        return None
    symbol = YAHOO_SYMBOL.get(symbol.upper(), symbol)
    tdate = datetime.date.fromisoformat(target)
    p1 = int(datetime.datetime.combine(
        tdate - datetime.timedelta(days=1), datetime.time.min,
        tzinfo=datetime.timezone.utc).timestamp())
    p2 = int(datetime.datetime.combine(
        tdate + datetime.timedelta(days=2), datetime.time.min,
        tzinfo=datetime.timezone.utc).timestamp())
    for attempt in range(3):
        host = "query1" if attempt % 2 == 0 else "query2"
        url = (f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}"
               f"?period1={p1}&period2={p2}&interval=1d")
        try:
            out = subprocess.run(
                ["curl", "-s", "--max-time", "25", "-H",
                 "User-Agent: Mozilla/5.0", url],
                capture_output=True, text=True, timeout=35)
            res = json.loads(out.stdout)["chart"]["result"][0]
            q = res["indicators"]["quote"][0]
            meta_close = res.get("meta", {}).get("regularMarketPrice")
            for i, t in enumerate(res["timestamp"]):
                if datetime.datetime.fromtimestamp(
                        t, datetime.timezone.utc).strftime(
                        "%Y-%m-%d") != target:
                    continue
                o, h, l = q["open"][i], q["high"][i], q["low"][i]
                c, v = q["close"][i], q["volume"][i]
                if c is None:
                    c = meta_close
                if None in (o, h, l, c) or not (l <= c <= h):
                    return None
                if prev_close and abs(c / prev_close - 1) > 0.35:
                    return None
                return {"date": target, "open": float(o), "high": float(h),
                        "low": float(l), "close": float(c),
                        "volume": int(v) if v else 0}
            return None
        except Exception:  # noqa: BLE001 — retried, then counted missing
            time.sleep(1.5 * (attempt + 1))
    return None


def _prior_closes(symbols: set[str], target: str) -> dict[str, float]:
    """Each symbol's close on its latest bar BEFORE `target`, read from
    the target month's partition and the one before it — one bounded
    scan for the whole set (the sanity gate's reference). A symbol with
    no bar in either partition gets no gate reference (the recovery
    drivers behaved the same way)."""
    store = CanonicalStore()
    tdate = datetime.date.fromisoformat(target)
    prev_month = (tdate.replace(day=1)
                  - datetime.timedelta(days=1)).strftime("%Y-%m")
    best: dict[str, tuple[str, float]] = {}
    for month in (prev_month, target[:7]):
        path = os.path.join(store.root, "bars", f"{month}.jsonl")
        if not os.path.exists(path):
            continue
        with open(path) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                s, d = r.get("symbol"), r.get("date")
                if s in symbols and d and d < target:
                    if s not in best or d > best[s][0]:
                        best[s] = (d, r["close"])
    return {s: c for s, (_, c) in best.items()}


def _yahoo_fallback(symbols: list[str], target: str,
                    index: dict[str, set[str]],
                    append_lock: threading.Lock) -> int:
    """Fill still-missing TARGET-session bars from Yahoo; returns the
    number of bars appended. Fetches run in a small pool; appends are
    serialized on the run's append lock against its shared date index
    (the recovery drivers' discipline). Target session only — this
    never touches historical gaps; a symbol Yahoo cannot fill stays
    missing and the verdict reflects it."""
    if not symbols:
        return 0
    prev = _prior_closes(set(symbols), target)
    prov = _yahoo_prov()
    filled = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = {ex.submit(_fetch_yahoo_bar, s, target, prev.get(s)): s
                   for s in symbols}
        for fut in as_completed(futures):
            sym = futures[fut]
            try:
                bar = fut.result()
            except Exception:  # noqa: BLE001 — stays missing, verdict's job
                bar = None
            if bar is None:
                continue
            with append_lock:
                filled += len(append_bars(
                    sym, [bar], prov, _seen=index.setdefault(sym, set())))
    if filled:
        print(f"[daily] self-check: Yahoo fallback filled {filled} "
              f"target-session bar(s) for {target}", flush=True)
    return filled


def _self_check(syms: list[str], target: str, window_start: str,
                index: dict[str, set[str]], append_lock: threading.Lock,
                fetched_target: dict[str, bool]) -> dict:
    """Verify the target session landed; retry the missing once; report.

    Verdicts: "pass" (complete within tolerance), "no_session" (the
    target is not a trading day per the NYSE calendar — reachable only
    via an explicit --date on a holiday/weekend; a pass, not a failure),
    or "shortfall" (symbols still missing after the retry, beyond
    tolerance). A genuine trading day whose bellwether bars are absent
    is NEVER a no_session: the vendor has not published yet (or a fetch
    failed), so the run falls through to the retry pass and is graded —
    the 2026-10-13 run called a full trading day a holiday this way.
    """
    present = _target_presence(target)
    missing = [s for s in syms if s not in present]

    bellwether_in_store = any(b in present for b in BELLWETHERS)
    bellwether_fetched = any(fetched_target.get(b) for b in BELLWETHERS)
    if missing and not bellwether_in_store and not bellwether_fetched:
        if not bf.is_trading_day(datetime.date.fromisoformat(target)):
            result = {"target": target, "verdict": "no_session",
                      "present": len(present), "universe": len(syms),
                      "missing": missing[:50], "missing_count": len(missing),
                      "note": "target is not a trading day per the NYSE "
                              "calendar and no bellwether bar exists — "
                              "session did not trade"}
            _log({"event": "self_check", **result})
            print(f"[daily] self-check: NO_SESSION {target} — not a "
                  f"trading day; treating as non-trading day (pass)",
                  flush=True)
            return result
        print(f"[daily] self-check: {target} IS a trading day but no "
              f"bellwether bar is present yet (vendor publish lag or "
              f"fetch failure) — retrying missing symbols and grading "
              f"the result; this is never a silent no_session", flush=True)

    # Vendor-wide outage signature: a trading day where NO bellwether
    # was fetched or is in store means the primary source served
    # nothing for the session at all. The serial per-symbol Nasdaq
    # retry below would grind the full missing set against the same
    # dead source (2026-10-20: 620 symbols, ~33 min, killed before it
    # ever reached the Yahoo fallback) — skip it and go straight to
    # the parallel Yahoo fallback, which is the path that can actually
    # fill a vendor-wide hole. Per-symbol misses with bellwethers
    # present keep the normal retry.
    vendor_wide_outage = bool(
        missing and not bellwether_in_store and not bellwether_fetched
        and bf.is_trading_day(datetime.date.fromisoformat(target)))
    if vendor_wide_outage:
        print(f"[daily] self-check: vendor-wide outage signature on "
              f"{target} — skipping the serial Nasdaq retry and going "
              f"straight to the Yahoo fallback", flush=True)
        _log({"event": "self_check_vendor_wide_outage", "target": target,
              "missing_count": len(missing)})

    retried = 0
    if missing and not vendor_wide_outage:
        print(f"[daily] self-check: {len(missing)} symbols missing "
              f"{target}; retrying once", flush=True)
        for sym in missing:
            retried += 1
            try:
                refresh_one(sym, window_start, target,
                            index.setdefault(sym, set()), append_lock)
            except Exception:  # noqa: BLE001 — counted in the recount
                pass
        present = _target_presence(target)
        missing = [s for s in syms if s not in present]

    # Last resort, after the Nasdaq retry: one Yahoo fetch per symbol
    # still missing the target session (Nasdaq publish lag — see
    # _yahoo_fallback). Failures stay missing and are graded below.
    yahoo_filled = _yahoo_fallback(missing, target, index, append_lock)
    if yahoo_filled:
        present = _target_presence(target)
        missing = [s for s in syms if s not in present]

    tolerance = max(SHORTFALL_MAX, int(len(syms) * SHORTFALL_FRACTION))
    verdict = "pass" if len(missing) <= tolerance else "shortfall"
    result = {"target": target, "verdict": verdict,
              "present": len(present), "universe": len(syms),
              "retried": retried, "yahoo_fallback_filled": yahoo_filled,
              "missing": missing[:50],
              "missing_count": len(missing), "tolerance": tolerance}
    _log({"event": "self_check", **result})
    if verdict == "pass":
        print(f"[daily] self-check: PASS {target} — {len(present)}/"
              f"{len(syms)} symbols present"
              + (f"; missing within tolerance: {', '.join(missing)}"
                 if missing else ""), flush=True)
    else:
        print(f"[daily] self-check: SHORTFALL {target} — "
              f"{len(missing)} symbols still missing after retry "
              f"(tolerance {tolerance}): {', '.join(missing[:50])}",
              flush=True)
    return result


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", type=str, default=None,
                    help="target session YYYY-MM-DD (default: latest "
                         "trading day, ET)")
    ap.add_argument("--symbols", type=str, default=None,
                    help="comma-separated subset (default: full universe)")
    ap.add_argument("--max-symbols", type=int, default=None)
    ap.add_argument("--workers", type=int, default=WORKERS)
    args = ap.parse_args()
    syms = ([s.strip().upper() for s in args.symbols.split(",") if s.strip()]
            if args.symbols else None)
    try:
        summary = run(symbols=syms, workers=args.workers,
                      max_symbols=args.max_symbols, target_date=args.date)
    except RuntimeError as e:
        print(f"[daily] FATAL: {e}", flush=True)
        sys.exit(2)
    if summary.get("self_check", {}).get("verdict") == "shortfall":
        sys.exit(1)


if __name__ == "__main__":
    main()
