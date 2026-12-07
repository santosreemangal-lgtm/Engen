"""Benchmark the local paper receipt-to-ledger window. No network, no RPC.

Window measured (stage ``paper_trader.process_persist``):

- t0: ``PaperTrader.process()`` is entered with a fully parsed transaction
  result already in memory (signature, trade signal and token-balance changes
  are synthetic literals built before timing starts; prices/amounts are
  therefore "injected" -- no price lookup, RPC call or HTTP request happens
  inside the timed window).
- t1: ``process()`` returns, which is after ``_persist_trade()``'s SQLite
  transaction has committed (the ``with connection:`` block has exited and
  the connection has been closed).

This measures ONLY the local validation + SQLite persist window on this
machine. It does not measure Solana RPC time, slot/confirmation time,
detection/polling delay, or any market-data fetch.

Usage:
    python3 tools/benchmark_paper_ledger.py [--fills 2000] [--warmup 200]

Before timing starts, ``--warmup`` fills (default 200) are run against a
separate throwaway database and are NOT recorded, so first-run effects
(interpreter warm-up, page-cache population, initial WAL setup) do not
contaminate the measured samples.

Prints count/mean/p50/p95/p99/max in milliseconds from
``engine.latency.LatencyRecorder``.
"""
import argparse
import sys
import tempfile
from pathlib import Path

# Running a script from tools/ places that directory first on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine.latency import LatencyRecorder
from engine.paper_trader import PaperTrader

STAGE = "paper_trader.process_persist"


def make_result(index):
    """Build one synthetic, already-parsed BUY result (built outside timing)."""
    return {
        "signature": f"benchmark-signature-{index}",
        "available": True,
        "status": "success",
        "trade_signal": {
            "classification": "BUY_CANDIDATE",
            "asset_mints": ["TOKEN_A"],
            "quote_mints": ["USDC"],
        },
        "token_balance_changes": [
            {"mint": "TOKEN_A", "delta_amount": "500", "decimals": 2},
            {"mint": "USDC", "delta_amount": "-1000000", "decimals": 6},
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fills", type=int, default=2000)
    parser.add_argument("--warmup", type=int, default=200)
    args = parser.parse_args()
    if args.fills < 1:
        parser.error("--fills must be positive")
    if args.warmup < 0:
        parser.error("--warmup must be non-negative")

    # Warm-up: untimed fills on a throwaway database, excluded from the
    # recorder, so cold-start effects are not measured as samples.
    if args.warmup:
        with tempfile.TemporaryDirectory(prefix="engen-paper-ledger-warmup-") as warm_dir:
            warm_trader = PaperTrader(
                {"USDC": str(args.warmup + 100)},
                db_path=Path(warm_dir) / "paper_warmup.db",
            )
            for i in range(args.warmup):
                outcome = warm_trader.process(make_result(f"warmup-{i}"))
                if outcome.get("status") != "PAPER_FILLED":
                    raise RuntimeError(f"Warm-up fill failed: {outcome!r}")

    recorder = LatencyRecorder(max_samples=max(args.fills, 1))

    with tempfile.TemporaryDirectory(prefix="engen-paper-ledger-bench-") as temp_dir:
        db_path = Path(temp_dir) / "paper_benchmark.db"
        # Quote balance must cover every fill: each BUY spends exactly 1 USDC.
        trader = PaperTrader({"USDC": str(args.fills + 100)}, db_path=db_path)

        # Pre-build every input so input construction is never timed.
        results = [make_result(i) for i in range(args.fills)]

        filled = 0
        for result in results:
            with recorder.measure(STAGE):
                outcome = trader.process(result)
            if outcome.get("status") != "PAPER_FILLED":
                raise RuntimeError(f"Expected PAPER_FILLED, got: {outcome!r}")
            filled += 1

        # Every fill must have been processed (the uncapped dedup set is
        # the proof), while retained trade history is capped at
        # PAPER_HISTORY_LIMIT entries by design (Sann's 100-entry demo
        # history cap) — so retained trades are min(fills, cap), not fills.
        if len(trader.processed_signatures) != args.fills:
            raise RuntimeError(
                f"Expected {args.fills} processed fills, got "
                f"{len(trader.processed_signatures)}"
            )
        expected_retained = min(args.fills, trader.paper_history_limit)
        if len(trader.trades) != expected_retained:
            raise RuntimeError(
                f"Expected {expected_retained} retained trades "
                f"(cap {trader.paper_history_limit}), got {len(trader.trades)}"
            )

    summary = recorder.summary()[STAGE]
    print(f"benchmark: PaperTrader.process() -> SQLite persist (local window only)")
    print(f"warmup_fills_excluded: {args.warmup}")
    print(f"fills: {filled}")
    print(f"count: {summary['count']}")
    print(f"mean_ms: {summary['mean_ms']}")
    print(f"p50_ms: {summary['p50_ms']}")
    print(f"p95_ms: {summary['p95_ms']}")
    print(f"p99_ms: {summary['p99_ms']}")
    print(f"max_ms: {summary['max_ms']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
