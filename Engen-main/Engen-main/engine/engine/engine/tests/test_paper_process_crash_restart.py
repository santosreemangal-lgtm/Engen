"""Real OS-process crash/restart tests for the paper engine.

Every other restart test in this suite reopens the ledger inside the SAME
Python process (a new ``PaperSimulator``/``PaperTrader`` instance on the
same SQLite file). That cannot catch failure modes that only appear when
the process actually dies: uncommitted buffers, a torn write at kill time,
or state that only ever lived in the dying process's memory.

This test closes that gap:

* a child Python process runs a paper-trading flow against temp DBs,
  committing two simulator fills and one trader fill, then creates a
  third (still unexecuted) order;
* the child signals via a marker file that those writes are committed,
  then blocks;
* the parent SIGKILLs it — no clean close, no atexit, no destructor;
* a NEW child process reopens the same DB files and verifies:
  exactly-once fills (retrying the filled signal/order is a no-op),
  the pending order survived and fills exactly once in the new process,
  balance conservation, and realised PnL equal to hand-computed values.

Synchronisation is via marker files only (no timing sleeps in the
parent), so the test is deterministic: the kill can only land after the
child has committed the fills it reported.

Hand-computed expectations (zero slippage/fees/network cost):
  BUY  3.333 TOKEN_A @ 10  -> quote 10000 - 33.33        = 9966.67,  asset 3.333
  SELL 1.6665        @ 12  -> quote 9966.67 + 19.998     = 9986.668, asset 1.6665
  --- SIGKILL / restart ---
  SELL 1.6665        @ 15  -> quote 9986.668 + 24.9975   = 10011.6655, asset 0
  Realised PnL (average cost 10/unit):
    sell 1: 1.6665 * (12 - 10) = 3.333
    sell 2: 1.6665 * (15 - 10) = 8.3325
    total                      = 11.6655

Paper/demo only: no RPC, signing, or broadcasting is involved.
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path

# The child program. It is written to the temp dir and run as a separate
# OS process with the engine package root on PYTHONPATH. argv:
#   child.py victim <workdir>   -- run the flow, then block until killed
#   child.py verify <workdir>   -- reopen, retry, finish the pending
#                                  order, dump observations to JSON
CHILD_SCRIPT = r'''
import json
import os
import sys
import time
from decimal import Decimal
from pathlib import Path

from engine.pnl import MarketPrice
from engine.paper_simulator import PaperSimulator
from engine.paper_trader import PaperTrader

NOW = "2026-10-26T12:00:00Z"
MINT = "TOKEN_A"
QUOTE = "USD_STABLE"


def price(value):
    return MarketPrice(
        MINT, Decimal(value), "USD", "test-price-feed", NOW,
        liquidity_usd=Decimal("50000"),
        liquidity_source="test-liquidity-feed",
        liquidity_observed_at=NOW,
    )


def execute(simulator, order, value):
    return simulator.execute_order(
        order["order_id"], price(value), now=NOW,
        slippage_bps=0, fee_bps=0, network_cost="0")


def marker(workdir, name):
    path = workdir / name
    with open(path, "w") as handle:
        handle.write("ok")
        handle.flush()
        os.fsync(handle.fileno())


def trader_transaction():
    # Same fixture shape as test_paper_trader: +5 TOKEN_A, -1 USDC.
    return {
        "signature": "demo-signature",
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


def victim(workdir):
    sim_db = workdir / "simulator.db"
    trader_db = workdir / "paper.db"
    simulator = PaperSimulator({QUOTE: "10000"}, db_path=sim_db)
    buy = simulator.create_order(
        "buy-1", "BUY", MINT, "3.333", QUOTE, created_at=NOW)
    result = execute(simulator, buy, "10")
    assert result["status"] == "FILLED", result
    marker(workdir, "buy-filled")

    sell_1 = simulator.create_order(
        "sell-1", "SELL", MINT, "1.6665", QUOTE, created_at=NOW)
    result = execute(simulator, sell_1, "12")
    assert result["status"] == "FILLED", result
    marker(workdir, "sell1-filled")

    trader = PaperTrader({"USDC": 10}, db_path=trader_db)
    result = trader.process(trader_transaction())
    assert result["status"] == "PAPER_FILLED", result
    marker(workdir, "trader-filled")

    # An order created (and persisted) but NOT executed when the kill
    # lands: it must survive as a live CREATED order.
    simulator.create_order(
        "sell-2", "SELL", MINT, "1.6665", QUOTE, created_at=NOW)
    marker(workdir, "ready-to-kill")

    # Block until the parent kills us (or, in a manual run, releases us).
    while not (workdir / "release").exists():
        time.sleep(0.05)


def verify(workdir):
    sim_db = workdir / "simulator.db"
    trader_db = workdir / "paper.db"
    out = {}

    # Reopen with a different seed balance: persisted state must win.
    simulator = PaperSimulator({QUOTE: "1"}, db_path=sim_db)
    out["fills_after_crash"] = len(simulator.fills)
    out["balances_after_crash"] = {
        mint: str(amount) for mint, amount in simulator.balances.items()}
    pending = [order for order in simulator.orders.values()
               if order["signal_id"] == "sell-2"]
    assert len(pending) == 1, simulator.orders
    out["pending_sell2_status"] = pending[0]["status"]

    # Exactly-once: retrying the pre-crash filled signal/order is a no-op.
    duplicate = simulator.create_order(
        "buy-1", "BUY", MINT, "3.333", QUOTE, created_at=NOW)
    out["duplicate_signal_status"] = duplicate["status"]
    buy_order = next(order for order in simulator.orders.values()
                     if order["signal_id"] == "buy-1")
    retry = execute(simulator, buy_order, "10")
    out["retry_filled_order_status"] = retry["status"]
    out["fills_after_retries"] = len(simulator.fills)

    # The order that was pending at kill time fills exactly once here.
    result = execute(simulator, pending[0], "15")
    out["sell2_status"] = result["status"]
    out["fills_final"] = len(simulator.fills)
    out["balances_final"] = {
        mint: str(amount) for mint, amount in simulator.balances.items()}
    summary = simulator.pnl_summary()
    out["realized_pnl"] = summary["realized_by_mint"][MINT]["pnl"]
    out["realized_status"] = summary["realized_by_mint"][MINT]["status"]

    # Trader: the pre-crash signature is a duplicate after a real
    # process restart; balances and trade count are untouched.
    trader = PaperTrader({"USDC": 999}, db_path=trader_db)
    again = trader.process(trader_transaction())
    out["trader_duplicate_status"] = again["status"]
    out["trader_balances"] = trader.get_balances()
    out["trader_trades"] = len(trader.trades)

    (workdir / "results.json").write_text(json.dumps(out, sort_keys=True))


if __name__ == "__main__":
    mode, workdir = sys.argv[1], Path(sys.argv[2])
    if mode == "victim":
        victim(workdir)
    elif mode == "verify":
        verify(workdir)
    else:
        raise SystemExit("unknown mode: " + mode)
'''


def _engine_root():
    """Directory to put on PYTHONPATH so ``import engine...`` works:
    the ancestor of this test file that contains engine/paper_simulator.py.
    """
    for ancestor in Path(__file__).resolve().parents:
        if (ancestor / "engine" / "paper_simulator.py").is_file():
            return ancestor
    raise RuntimeError("could not locate engine package root")


class PaperProcessCrashRestartTests(unittest.TestCase):
    def _wait_for_marker(self, process, marker_path, stderr_path,
                         timeout=60.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if marker_path.exists():
                return
            if process.poll() is not None:
                self.fail(
                    "child exited early with code %s; stderr:\n%s"
                    % (process.returncode, stderr_path.read_text()))
            time.sleep(0.02)
        self.fail("child did not reach marker %s within %.0fs; stderr:\n%s"
                  % (marker_path.name, timeout, stderr_path.read_text()))

    def test_sigkill_mid_flow_restart_exactly_once_and_conserved(self):
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            child = workdir / "child.py"
            child.write_text(CHILD_SCRIPT)
            env = dict(os.environ)
            env["PYTHONPATH"] = os.pathsep.join(
                [str(_engine_root()), env.get("PYTHONPATH", "")])

            stderr_path = workdir / "victim.stderr"
            with open(stderr_path, "wb") as stderr:
                victim = subprocess.Popen(
                    [sys.executable, str(child), "victim", str(workdir)],
                    stdout=subprocess.DEVNULL, stderr=stderr, env=env)
                try:
                    # The kill may only land once the child has COMMITTED
                    # the two fills + trader fill and persisted the
                    # pending order — the marker is written after those
                    # calls return, so this is fully deterministic.
                    self._wait_for_marker(
                        victim, workdir / "ready-to-kill", stderr_path)
                    self.assertIsNone(victim.poll())
                    victim.send_signal(signal.SIGKILL)
                    victim.wait(timeout=30)
                finally:
                    if victim.poll() is None:
                        victim.kill()
                        victim.wait(timeout=30)
            # Proof the child really died by SIGKILL (no clean shutdown).
            self.assertEqual(victim.returncode, -signal.SIGKILL)

            verify_stderr = workdir / "verify.stderr"
            completed = subprocess.run(
                [sys.executable, str(child), "verify", str(workdir)],
                stdout=subprocess.DEVNULL,
                stderr=open(verify_stderr, "wb"), env=env, timeout=120)
            self.assertEqual(
                completed.returncode, 0,
                "verify child failed; stderr:\n" + verify_stderr.read_text())

            out = json.loads((workdir / "results.json").read_text())

            # State as the new process found it after the crash. Balances
            # are compared as Decimals: persisted Decimal arithmetic may
            # legitimately carry trailing zeros ("9986.6680").
            self.assertEqual(out["fills_after_crash"], 2)
            self.assertEqual(
                {mint: Decimal(amount) for mint, amount
                 in out["balances_after_crash"].items()},
                {"USD_STABLE": Decimal("9986.668"),
                 "TOKEN_A": Decimal("1.6665")})
            self.assertEqual(out["pending_sell2_status"], "CREATED")

            # Exactly-once across the process boundary.
            self.assertEqual(out["duplicate_signal_status"], "DUPLICATE")
            self.assertEqual(out["retry_filled_order_status"], "REJECTED")
            self.assertEqual(out["fills_after_retries"], 2)

            # The pending order filled once in the new process; final
            # balances and PnL match the hand-computed values exactly.
            self.assertEqual(out["sell2_status"], "FILLED")
            self.assertEqual(out["fills_final"], 3)
            self.assertEqual(
                {mint: Decimal(amount) for mint, amount
                 in out["balances_final"].items()},
                {"USD_STABLE": Decimal("10011.6655"),
                 "TOKEN_A": Decimal("0")})
            self.assertEqual(Decimal(out["realized_pnl"]),
                             Decimal("11.6655"))
            self.assertEqual(out["realized_status"], "calculated")

            # PaperTrader survived the same kill with exactly-once intact.
            self.assertEqual(out["trader_duplicate_status"], "DUPLICATE")
            self.assertEqual(out["trader_balances"],
                             {"USDC": "9", "TOKEN_A": "5"})
            self.assertEqual(out["trader_trades"], 1)


if __name__ == "__main__":
    unittest.main()
