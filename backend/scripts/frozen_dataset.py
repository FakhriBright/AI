"""Frozen dataset (snapshot) for reproducible replays and outcome evaluation.

A snapshot is ONE gzip-compressed JSON file holding, for one symbol, the
candles of every analysis timeframe exactly as the MT5 bridge returned them
(time, OHLC, tick volume, recorded spread; original order kept) and the
symbol metadata (`SymbolInfo` fields as returned). Loading a snapshot never
contacts the bridge.

Format "fr-quant-snapshot/1":
  {
    "format": "fr-quant-snapshot/1",
    "symbol": "XAUUSDm",
    "as_of_utc": "...",        # capture time: bars closing after it were still forming
    "symbol_info": {...SymbolInfo fields, as returned...},
    "timeframes": {"M1": {"requested": 3500, "received": 3500,
                          "forming_last": true,   # last bar not closed at as_of
                          "candles": [[time_utc_iso, open, high, low, close,
                                       tick_volume, spread_points_or_null], ...]}, ...},
    "unavailable": [...],      # data the bridge does not provide (not invented)
    "assumptions": [...],      # how the data is interpreted downstream
    "capture": {...},          # created_utc, source; NOT part of the hash
    "dataset_id": "sha256:..." # hash of the canonical content (see below)
  }

`dataset_id` = SHA-256 of the canonical JSON (sorted keys, no whitespace) of
every key except "capture" and "dataset_id", so the same market data always
has the same id whenever / wherever it was captured. Floats are written with
Python's shortest round-trip repr, so values reload bit-identical.

Writing is exclusive (`open(..., "xb")`): an existing file is never
overwritten. Loading re-computes the hash and refuses a mismatch.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # backend root

from app.services.analysis.candles import candle_close_time  # noqa: E402
from app.services.market_data.base import Candle, SymbolInfo  # noqa: E402

FORMAT = "fr-quant-snapshot/1"

# Data the bridge does not provide; recorded so nothing is silently assumed.
UNAVAILABLE = [
    "historical ask prices (candles carry one price series)",
    "intrabar tick sequence (order of high/low inside a bar)",
    "commission per lot",
    "swap / overnight financing",
    "bridge 'truncated' flag (dropped by the backend provider; requested vs received counts kept instead)",
]
ASSUMPTIONS = [
    "candle OHLC are Bid prices (MT5 default chart price); the bridge contract does not state it",
    "candle 'spread' is that bar's spread in points (MT5 MqlRates.spread); whether it is the bar's minimum, "
    "open or last spread is not documented by the bridge",
    "symbol_info.spread_current is the spread at capture time only, not historical",
]


def _iso(dt: datetime) -> str:
    dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _candle_row(c: Candle) -> list[Any]:
    return [_iso(c.time_utc), c.open, c.high, c.low, c.close, c.tick_volume, c.spread]


def _canonical(content: dict[str, Any]) -> bytes:
    return json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def dataset_hash(snapshot: dict[str, Any]) -> str:
    content = {k: v for k, v in snapshot.items() if k not in ("capture", "dataset_id")}
    return "sha256:" + hashlib.sha256(_canonical(content)).hexdigest()


def build_snapshot(
    symbol: str,
    data: dict[str, list[Candle]],
    info: SymbolInfo,
    requested: dict[str, int] | None = None,
    source: str = "mt5_bridge",
    as_of: datetime | None = None,
) -> dict[str, Any]:
    """Snapshot dict from provider output (the objects ReplayProvider uses).

    `as_of` = when the data was taken (default: now). It is part of the hashed
    content: a bar closing after it was still forming (partial OHLC) and is
    flagged; the evaluator only uses bars closed at as_of."""
    as_of = as_of or datetime.now(timezone.utc)
    snap: dict[str, Any] = {
        "format": FORMAT,
        "symbol": symbol,
        "as_of_utc": _iso(as_of),
        "symbol_info": info.model_dump(),
        "timeframes": {
            tf: {
                "requested": (requested or {}).get(tf),
                "received": len(candles),
                "forming_last": bool(candles) and candle_close_time(candles[-1].time_utc, tf) > as_of,
                "candles": [_candle_row(c) for c in candles],
            }
            for tf, candles in data.items()
        },
        "unavailable": list(UNAVAILABLE),
        "assumptions": list(ASSUMPTIONS),
        "capture": {"created_utc": datetime.now(timezone.utc).isoformat(), "source": source},
    }
    snap["dataset_id"] = dataset_hash(snap)
    return snap


def gzip_bytes(raw: bytes) -> bytes:
    """The ONE compression used for snapshot files and stdout capture: no file
    name, mtime 0 -> bytes depend on the content only (stable across Python
    versions, unlike mixing gzip.compress and GzipFile)."""
    import io

    buf = io.BytesIO()
    with gzip.GzipFile(filename="", fileobj=buf, mode="wb", mtime=0) as gz:
        gz.write(raw)
    return buf.getvalue()


def snapshot_bytes(snapshot: dict[str, Any]) -> bytes:
    return gzip_bytes(json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def write_snapshot(snapshot: dict[str, Any], path: str) -> str:
    """Write exclusively (never overwrites). Returns the dataset id."""
    if dataset_hash(snapshot) != snapshot.get("dataset_id"):
        raise ValueError("snapshot content does not match its dataset_id")
    data = snapshot_bytes(snapshot)
    with open(path, "xb") as fh:  # FileExistsError if the file exists
        fh.write(data)
    return snapshot["dataset_id"]


def read_snapshot(path: str) -> dict[str, Any]:
    with gzip.open(path, "rb") as gz:
        snap = json.loads(gz.read())
    if snap.get("format") != FORMAT:
        raise ValueError(f"unsupported snapshot format {snap.get('format')!r}")
    if not snap.get("as_of_utc"):
        raise ValueError("snapshot has no as_of_utc (cannot tell closed from forming bars)")
    expected = dataset_hash(snap)
    if snap.get("dataset_id") != expected:
        raise ValueError(f"dataset_id mismatch: file says {snap.get('dataset_id')}, content is {expected}")
    return snap


def closed_rows(snapshot: dict[str, Any], tf: str) -> list[list[Any]]:
    """Candle rows of `tf` that were CLOSED at the snapshot's as_of time."""
    as_of = datetime.fromisoformat(snapshot["as_of_utc"])
    return [r for r in snapshot["timeframes"][tf]["candles"]
            if candle_close_time(datetime.fromisoformat(r[0]), tf) <= as_of]


def to_provider_data(snapshot: dict[str, Any]) -> tuple[dict[str, list[Candle]], SymbolInfo]:
    """The same (data, info) objects fetch() returns, rebuilt from the snapshot."""
    data = {
        tf: [
            Candle(time_utc=row[0], open=row[1], high=row[2], low=row[3], close=row[4],
                   tick_volume=row[5], spread=row[6])
            for row in block["candles"]
        ]
        for tf, block in snapshot["timeframes"].items()
    }
    return data, SymbolInfo(**snapshot["symbol_info"])


async def capture(symbol: str) -> dict[str, Any]:
    """Fetch once from the live bridge (read-only) with replay_strategy's counts.

    as_of = the time BEFORE the first request: a bar closing after it may have
    been fetched while still forming, so it is never treated as closed."""
    from scripts.replay_strategy import FETCH, fetch

    started = datetime.now(timezone.utc)
    data, info = await fetch(symbol)
    return build_snapshot(symbol, data, info, requested=dict(FETCH), as_of=started)


def main() -> None:
    """python scripts/frozen_dataset.py capture SYMBOL OUT.json.gz | -   (- = write to stdout)
    python scripts/frozen_dataset.py info SNAPSHOT.json.gz"""
    import asyncio

    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "capture":
        snap = asyncio.run(capture(sys.argv[2]))
        out = sys.argv[3]
        if out == "-":
            sys.stdout.buffer.write(snapshot_bytes(snap))
        else:
            write_snapshot(snap, out)
        print(f"captured {snap['symbol']} {snap['dataset_id']}", file=sys.stderr)
    elif cmd == "info":
        snap = read_snapshot(sys.argv[2])
        print(json.dumps({
            "dataset_id": snap["dataset_id"], "symbol": snap["symbol"], "as_of_utc": snap["as_of_utc"],
            "capture": snap.get("capture"),
            "timeframes": {tf: {"requested": b["requested"], "received": b["received"],
                                "first": b["candles"][0][0] if b["candles"] else None,
                                "last": b["candles"][-1][0] if b["candles"] else None,
                                "forming_last": b["forming_last"],
                                "spread_missing": sum(1 for r in b["candles"] if r[6] is None)}
                           for tf, b in snap["timeframes"].items()},
            "symbol_info": snap["symbol_info"], "unavailable": snap["unavailable"],
        }, indent=1))
    else:
        print(main.__doc__)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
