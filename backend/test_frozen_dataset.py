"""Frozen dataset: round trip, dataset id, exclusive write, tamper detection,
and identical closed-candle boundaries for the replay provider.

Synthetic candles only (no bridge). Run:  python test_frozen_dataset.py
"""

import asyncio
import gzip
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.services.market_data.base import Candle, SymbolInfo  # noqa: E402
from scripts.frozen_dataset import (  # noqa: E402
    FORMAT, build_snapshot, closed_rows, dataset_hash, read_snapshot, to_provider_data, write_snapshot,
)
from scripts.evaluate_snapshot import bars_from_snapshot  # noqa: E402
from scripts.replay_strategy import ReplayProvider  # noqa: E402

passed = failed = 0
T0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
MIN = {"M1": 1, "M5": 5, "H1": 60}


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS {name}")
    else:
        failed += 1
        print(f"FAIL {name} {detail}")


def info(**kw):
    base = dict(symbol="XAUUSDm", digits=3, point=0.001, tick_size=0.001, tick_value=0.1, contract_size=100.0,
                volume_min=0.01, volume_step=0.01, volume_max=200.0, currency_base="XAU", currency_profit="USD",
                spread_current=160)
    base.update(kw)
    return SymbolInfo(**base)


def data():
    out = {}
    for tf, m in MIN.items():
        out[tf] = [
            Candle(time_utc=T0 + timedelta(minutes=m * i), open=3600.123 + i * 0.1, high=3600.987 + i * 0.1,
                   low=3599.001 + i * 0.1, close=3600.5 + i * 0.1 + 1e-12 * (i % 3),  # float noise must survive
                   tick_volume=100 + i, spread=None if i == 3 else 150 + i)
            for i in range(30)
        ]
    return out


def test_round_trip_identical():
    d, i = data(), info()
    snap = build_snapshot("XAUUSDm", d, i, requested={"M1": 30, "M5": 30, "H1": 40})
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "s.json.gz")
        sid = write_snapshot(snap, path)
        back = read_snapshot(path)
        d2, i2 = to_provider_data(back)
    check("format tag and id written", back["format"] == FORMAT and sid == back["dataset_id"] == snap["dataset_id"])
    same = all(
        [c.model_dump() for c in d[tf]] == [c.model_dump() for c in d2[tf]] for tf in d
    )
    check("every candle reloads identical (time, OHLC bit-exact, volume, spread incl. null)", same)
    check("candle order preserved", all([c.time_utc for c in d2[tf]] == [c.time_utc for c in d[tf]] for tf in d))
    check("timestamps stay timezone-aware UTC", all(c.time_utc.utcoffset() == timedelta(0) for c in d2["M1"]))
    check("symbol metadata reloads identical (digits, point, contract size, ...)", i2.model_dump() == i.model_dump())
    check("requested vs received counts kept (bridge truncation is visible)",
          back["timeframes"]["H1"]["requested"] == 40 and back["timeframes"]["H1"]["received"] == 30)
    check("unavailable data and assumptions are recorded, not invented",
          any("ask" in u for u in back["unavailable"]) and any("Bid" in a for a in back["assumptions"]))


AS_OF = T0 + timedelta(minutes=29, seconds=30)  # M1 bar 00:29 still forming


def test_forming_bars_flagged_and_excluded():
    snap = build_snapshot("XAUUSDm", data(), info(), as_of=AS_OF)
    tfs = snap["timeframes"]
    check("as_of_utc is stored in the hashed content", snap["as_of_utc"] == AS_OF.isoformat())
    check("last M1 bar (00:29, closes 00:30) flagged as forming", tfs["M1"]["forming_last"] is True)
    check("last H1 bar (far in the future of as_of) flagged as forming", tfs["H1"]["forming_last"] is True)
    m1 = closed_rows(snap, "M1")
    check("closed_rows drops the forming M1 bar (29 of 30 kept)",
          len(m1) == 29 and m1[-1][0] == (T0 + timedelta(minutes=28)).isoformat())
    bars = bars_from_snapshot(snap)
    check("the evaluator never walks a forming (partial) bar",
          len(bars) == 29 and bars[-1].time == T0 + timedelta(minutes=28))
    later = build_snapshot("XAUUSDm", data(), info(), as_of=AS_OF + timedelta(minutes=1))
    check("a different as_of is a different dataset (closed bars differ)", later["dataset_id"] != snap["dataset_id"])
    with tempfile.TemporaryDirectory() as tmp:
        legacy = {k: v for k, v in snap.items() if k != "as_of_utc"}
        legacy["dataset_id"] = dataset_hash(legacy)
        path = os.path.join(tmp, "legacy.json.gz")
        with open(path, "xb") as fh:
            fh.write(gzip.compress(json.dumps(legacy).encode(), mtime=0))
        try:
            read_snapshot(path)
            check("a snapshot without as_of_utc is refused", False)
        except ValueError:
            check("a snapshot without as_of_utc is refused", True)


def test_capture_as_of_is_taken_before_the_fetch():
    import scripts.frozen_dataset as fd
    import scripts.replay_strategy as rs

    calls = {}

    async def fake_fetch(symbol):
        calls["fetch_at"] = datetime.now(timezone.utc)
        await asyncio.sleep(0.05)
        return data(), info()

    orig = rs.fetch
    rs.fetch = fake_fetch
    try:
        snap = asyncio.run(fd.capture("XAUUSDm"))
    finally:
        rs.fetch = orig
    check("capture as_of <= start of the bridge fetch (a bar closing during the fetch is not 'closed')",
          datetime.fromisoformat(snap["as_of_utc"]) <= calls["fetch_at"])
    check("captured snapshot carries the requested counts", snap["timeframes"]["M1"]["requested"] == rs.FETCH["M1"])


def test_signals_from_replay_mapping():
    from scripts.evaluate_snapshot import signals_from_replay

    rep = {"entries": [
        {"t": "2026-12-01T18:00:00+00:00", "strategy": "sr_reversal", "dir": "bullish", "tf": "M5", "state": "ENTRY_VALID",
         "action": "BUY", "status": "confirmed_needs_risk", "entry": 3597.183, "stop": 3596.963, "target": 3606.097,
         "rr": 40.51, "rr_net": 20.74},
        {"t": "2026-12-01T18:05:00+00:00", "strategy": "x", "dir": "bullish", "tf": "M5", "state": "WATCH",
         "action": "WAIT", "status": "waiting", "entry": None, "stop": None, "target": None, "rr": None, "rr_net": None},
    ]}
    sigs, rejected = signals_from_replay("XAUUSDm", rep)
    check("only BUY/SELL replay steps become signals", len(sigs) == 1 and rejected == [])
    s = sigs[0]
    check("signal keeps the Trade Plan levels verbatim and the step close time",
          (s.entry, s.stop, s.target, s.direction) == (3597.183, 3596.963, 3606.097, "bullish")
          and s.time == datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc))
    check("signal id is traceable (symbol, time, strategy, direction, timeframe)",
          s.id == "XAUUSDm:2026-12-01T18:00:00+00:00:sr_reversal:bullish:M5")
    check("signal records the plan status and the lifecycle state it was taken in",
          s.extra["plan_status"] == "confirmed_needs_risk" and s.extra["lifecycle_state"] == "ENTRY_VALID")


def test_signal_eligibility_contract():
    from scripts.evaluate_snapshot import signal_eligibility, signals_from_replay

    ok = {"t": "2026-11-30T00:10:00+00:00", "strategy": "supply_demand_reaction", "dir": "bearish", "tf": "M5",
          "state": "ENTRY_VALID", "action": "SELL", "status": "confirmed_needs_risk",
          "entry": 3684.628, "stop": 3695.248, "target": 3641.039, "rr": 4.1, "rr_net": 4.01}
    check("confirmed_needs_risk + ENTRY_VALID + SELL is executable (only sizing missing)", signal_eligibility(ok) is None)
    check("ready_for_manual_review + ENTRY_VALID is executable", signal_eligibility({**ok, "status": "ready_for_manual_review"}) is None)
    bad = [
        {**ok, "status": "confirmed_needs_target"},
        {**ok, "status": "rr_below_minimum"},
        {**ok, "status": "strategy_not_confirmed"},
        {**ok, "status": "stop_integrity_failed"},
        {**ok, "state": "WAITING_CONFIRMATION"},
        {**ok, "state": None},
        {**ok, "target": None},
    ]
    sigs, rejected = signals_from_replay("XAUUSDm", {"entries": bad + [{**ok, "action": "WAIT"}]})
    check("a BUY/SELL row with a non-executable status, a non-ENTRY_VALID lifecycle or missing levels is never a signal",
          sigs == [] and len(rejected) == len(bad), [r["reason"] for r in rejected])
    check("contract breaks are reported with their reason (not silently dropped)",
          all(r["reason"] and r["t"] == ok["t"] for r in rejected))


def test_data_coverage_breakdown():
    from scripts.evaluate_snapshot import data_coverage

    t0 = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)
    m5 = [SimpleNamespace(time_utc=t0 + timedelta(minutes=5 * k)) for k in range(80)]   # 00:00 .. 06:35
    m1_start = t0 + timedelta(minutes=60)                                               # M1 starts 01:00
    m1 = [SimpleNamespace(time_utc=m1_start + timedelta(minutes=k)) for k in range(5 * 68) if not 100 <= k < 110]
    window = [(t0 - timedelta(minutes=5)).isoformat(), (t0 + timedelta(minutes=400)).isoformat()]
    cov = data_coverage({"M5": m5, "M1": m1}, window, evaluated=5)
    check("steps before the snapshot's first M1 bar are 'before_m1_coverage' (fetch depth, not a market gap)",
          cov["before_m1_coverage"] == 12, cov)
    check("steps with 1..199 closed M1 bars are warm-up", cov["m1_warmup"] > 0 and cov["steps"] == 80, cov)
    check("M5 bars without any M1 bar inside coverage are counted as genuine M1 gaps", cov["m1_gap_bars_inside_coverage"] == 2, cov)
    check("breakdown adds up and reports evaluated market hours, never the requested window",
          cov["before_m1_coverage"] + cov["m1_warmup"] + cov["sufficient_m1_not_evaluated"] + cov["evaluated"] == cov["steps"]
          and cov["evaluated_market_hours"] == round(5 * 5 / 60, 2), cov)


def test_trace_output_is_valid_json_with_none_keys():
    import json as _json

    from scripts.trace_decisions import PASSED_ALL, json_safe_keys

    out = {"reaction_first_fail": {PASSED_ALL: 1, "rr_min": 3}, "active_states": {None: 2, "WATCH": 1},
           "nested": [{None: {"x": 1}}]}
    raw = _json.dumps(json_safe_keys(out), sort_keys=True)
    back = _json.loads(raw)
    check("trace JSON serializes mixed None / str keys (XAU max-window crash)",
          back["active_states"] == {"none": 2, "WATCH": 1} and back["nested"] == [{"none": {"x": 1}}]
          and back["reaction_first_fail"][PASSED_ALL] == 1)


def test_dataset_id():
    d, i = data(), info()
    a = build_snapshot("XAUUSDm", d, i, as_of=AS_OF)
    b = build_snapshot("XAUUSDm", d, i, as_of=AS_OF)
    b["capture"]["created_utc"] = "1999-01-01T00:00:00+00:00"
    check("dataset id ignores capture time / source", dataset_hash(a) == dataset_hash(b) == a["dataset_id"])
    d2 = data()
    d2["M1"][5] = d2["M1"][5].model_copy(update={"high": d2["M1"][5].high + 0.001})
    c = build_snapshot("XAUUSDm", d2, i, as_of=AS_OF)
    check("one changed price -> a different dataset id", c["dataset_id"] != a["dataset_id"])
    e = build_snapshot("XAUUSDm", d, info(spread_current=999), as_of=AS_OF)
    check("changed metadata -> a different dataset id", e["dataset_id"] != a["dataset_id"])


def test_never_overwrites_and_detects_tampering():
    snap = build_snapshot("XAUUSDm", data(), info())
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "s.json.gz")
        write_snapshot(snap, path)
        before = open(path, "rb").read()
        try:
            write_snapshot(snap, path)
            check("second write to the same path is refused", False)
        except FileExistsError:
            check("second write to the same path is refused (FileExistsError)", True)
        check("existing file left byte-identical", open(path, "rb").read() == before)
        other = os.path.join(tmp, "s2.json.gz")
        write_snapshot(snap, other)
        check("same content -> byte-identical gzip file (mtime fixed, no name in header)", open(other, "rb").read() == before)
        from scripts.frozen_dataset import snapshot_bytes

        check("file bytes == the stdout capture bytes (one shared compression function)", before == snapshot_bytes(snap))
        raw = json.loads(gzip.decompress(before))
        raw["timeframes"]["M1"]["candles"][0][1] += 1.0
        bad = os.path.join(tmp, "bad.json.gz")
        with open(bad, "xb") as fh:
            fh.write(gzip.compress(json.dumps(raw).encode(), mtime=0))
        try:
            read_snapshot(bad)
            check("tampered snapshot is rejected", False)
        except ValueError as exc:
            check("tampered snapshot is rejected (dataset_id mismatch)", "mismatch" in str(exc))
        broken = dict(snap, dataset_id="sha256:wrong")
        try:
            write_snapshot(broken, os.path.join(tmp, "x.json.gz"))
            check("a snapshot whose id does not match is never written", False)
        except ValueError:
            check("a snapshot whose id does not match is never written", True)


def test_replay_provider_boundaries_identical():
    d, i = data(), info()
    d2, i2 = to_provider_data(build_snapshot("XAUUSDm", d, i))
    a, b = ReplayProvider(d, i), ReplayProvider(d2, i2)
    ok = True
    for minutes in (0, 3, 7, 61, 125, 299, 600):
        now = T0 + timedelta(minutes=minutes, seconds=1)
        a.now = b.now = now
        for tf in MIN:
            ca = asyncio.run(a.get_candles("XAUUSDm", tf, 300))
            cb = asyncio.run(b.get_candles("XAUUSDm", tf, 300))
            ok &= [c.model_dump() for c in ca] == [c.model_dump() for c in cb]
        ok &= asyncio.run(a.symbol_info("XAUUSDm")).model_dump() == asyncio.run(b.symbol_info("XAUUSDm")).model_dump()
    check("ReplayProvider serves identical closed candles and per-bar spread from the snapshot", ok)
    b.now = T0 + timedelta(minutes=4, seconds=59)
    m5 = asyncio.run(b.get_candles("XAUUSDm", "M5", 300))
    check("closed-candle boundary: the M5 bar opened 00:00 is not closed at 00:04:59", m5 == [])
    b.now = T0 + timedelta(minutes=5)
    check("... and is closed at 00:05:00", len(asyncio.run(b.get_candles("XAUUSDm", "M5", 300))) == 1)
    b.now = T0 + timedelta(minutes=3, seconds=30)  # M1 bar 03:00 (null spread) still forming
    check("historical spread follows the newest CLOSED M1 bar", asyncio.run(b.symbol_info("XAUUSDm")).spread_current == 152)
    b.now = T0 + timedelta(minutes=4, seconds=30)
    check("... a null bar spread stays null (never invented)", asyncio.run(b.symbol_info("XAUUSDm")).spread_current is None)


def main():
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                check(name, False, repr(exc))
    print(f"\n{passed}/{passed + failed} passed")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
