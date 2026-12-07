"""E6 (100-entry demo-history cap with PnL checkpoint) and E2 (all-in BUY
sizing) regression tests for PaperSimulator."""
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from engine.pnl import MarketPrice
from engine.paper_simulator import MAX_HISTORY_ENTRIES, PaperSimulator


NOW = "2026-10-26T12:00:00Z"
MINT = "TOKEN_A"
FILLER = "TOKEN_B"
QUOTE = "USD_STABLE"


def price(mint, value="10"):
    return MarketPrice(
        mint, Decimal(value), "USD", "test-price-feed", NOW,
        liquidity_usd=Decimal("50000"), liquidity_source="test-liquidity-feed",
        liquidity_observed_at=NOW,
    )


def execute(simulator, signal, side, mint, quantity, value, **kwargs):
    kwargs.setdefault("slippage_bps", 0)
    kwargs.setdefault("fee_bps", 0)
    kwargs.setdefault("network_cost", "0")
    order = simulator.create_order(signal, side, mint, quantity, QUOTE, created_at=NOW)
    result = simulator.execute_order(order["order_id"], price(mint, value), now=NOW, **kwargs)
    assert result["status"] == "FILLED", result
    return result


def filler(simulator, index):
    return execute(simulator, f"filler-{index}", "BUY", FILLER, "1", "1")


def stored_counts(db_path):
    with sqlite3.connect(str(db_path)) as db:
        fills = db.execute("SELECT COUNT(*) FROM simulated_fills").fetchone()[0]
        orders = db.execute("SELECT COUNT(*) FROM simulated_orders").fetchone()[0]
    return fills, orders


TERMINAL = ("REJECTED", "CANCELLED")


def stored_status_counts(db_path):
    with sqlite3.connect(str(db_path)) as db:
        return dict(db.execute(
            "SELECT status, COUNT(*) FROM simulated_orders GROUP BY status").fetchall())


def reject(simulator, signal):
    """Reject via the normal path: a BUY whose cost exceeds the balance."""
    order = simulator.create_order(signal, "BUY", MINT, "1000000", QUOTE, created_at=NOW)
    result = simulator.execute_order(order["order_id"], price(MINT, "10"), now=NOW,
                                     slippage_bps=0, fee_bps=0, network_cost="0")
    assert result["status"] == "REJECTED", result
    return order["order_id"]


def terminal_orders(report):
    return [o for o in report["orders"] if o["status"] in TERMINAL]


class HistoryCapTests(unittest.TestCase):
    def test_cap_enforced_on_storage_and_report_oldest_evicted(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            simulator = PaperSimulator({QUOTE: "100000"}, db_path=db_path,
                                       max_history_entries=5)
            first = execute(simulator, "fill-0", "BUY", MINT, "1", "10")
            first_fill_id = first["fill"]["fill_id"]
            for index in range(1, 7):
                execute(simulator, f"fill-{index}", "BUY", MINT, "1", "10")
            self.assertEqual(len(simulator.fills), 5)
            report = simulator.report()
            self.assertEqual(len(report["fills"]), 5)
            self.assertLessEqual(len(report["orders"]), 5)
            self.assertNotIn(first_fill_id, [f["fill_id"] for f in report["fills"]])
            fills, orders = stored_counts(db_path)
            self.assertEqual(fills, 5)
            self.assertEqual(orders, 5)

    def test_default_cap_is_100(self):
        self.assertEqual(MAX_HISTORY_ENTRIES, 100)
        simulator = PaperSimulator({QUOTE: "100000"})
        self.assertEqual(simulator.max_history_entries, 100)
        for index in range(101):
            filler(simulator, index)
        report = simulator.report()
        self.assertEqual(len(report["fills"]), 100)
        self.assertEqual(len(simulator.fills), 100)

    def test_pnl_conserved_across_eviction(self):
        # BUY 10 @10, SELL 50% @15, SELL rest @15 with zero costs:
        # realised PnL must be exactly 25 + 25 = 50 whether or not the BUY
        # (and the first SELL) fills were evicted before the final SELL.
        def run(cap, db_path=None):
            simulator = PaperSimulator({QUOTE: "100000"}, db_path=db_path,
                                       max_history_entries=cap)
            execute(simulator, "buy-a", "BUY", MINT, "10", "10")
            for index in range(3):
                filler(simulator, index)
            execute(simulator, "sell-a-1", "SELL", MINT, "5", "15")
            for index in range(3, 8):
                filler(simulator, index)
            execute(simulator, "sell-a-2", "SELL", MINT, "5", "15")
            return simulator

        uncapped = run(1000)
        expected = uncapped.pnl_summary()
        self.assertEqual(Decimal(expected["realized_by_mint"][MINT]["pnl"]), Decimal("50"))

        with tempfile.TemporaryDirectory() as directory:
            capped = run(5, Path(directory) / "simulator.db")
            self.assertEqual(len(capped.fills), 5)
            self.assertEqual(capped.pnl_summary(), expected)
            self.assertEqual(capped.balances, uncapped.balances)
            # Ledger position for the closed mint is fully settled.
            self.assertEqual(capped.pnl_ledger.snapshot(MINT)["quantity"], "0")

    def test_unknown_basis_stays_unknown_after_eviction(self):
        def run(cap):
            simulator = PaperSimulator({QUOTE: "1000", MINT: "10"}, max_history_entries=cap)
            # Selling initial virtual assets has no acquisition history.
            execute(simulator, "sell-unknown", "SELL", MINT, "5", "10")
            for index in range(6):
                filler(simulator, index)
            return simulator

        uncapped_summary = run(1000).pnl_summary()
        self.assertIsNone(uncapped_summary["realized_by_mint"][MINT]["pnl"])
        capped_summary = run(3).pnl_summary()
        self.assertEqual(capped_summary, uncapped_summary)
        self.assertEqual(capped_summary["realized_by_mint"][MINT]["status"],
                         "unknown_cost_basis")

    def test_restart_after_eviction_preserves_pnl_and_dedup(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            simulator = PaperSimulator({QUOTE: "100000"}, db_path=db_path,
                                       max_history_entries=5)
            execute(simulator, "buy-a", "BUY", MINT, "10", "10")
            for index in range(6):
                filler(simulator, index)
            execute(simulator, "sell-a-1", "SELL", MINT, "5", "15")
            summary_before = simulator.pnl_summary()
            fills_before = len(simulator.report()["fills"])

            reopened = PaperSimulator({QUOTE: "1"}, db_path=db_path, max_history_entries=5)
            self.assertEqual(reopened.pnl_summary(), summary_before)
            self.assertEqual(len(reopened.report()["fills"]), fills_before)
            # The evicted BUY's signal_id must still deduplicate.
            duplicate = reopened.create_order("buy-a", "BUY", MINT, "10", QUOTE,
                                              created_at=NOW)
            self.assertEqual(duplicate["status"], "DUPLICATE")
            fills, _ = stored_counts(db_path)
            self.assertEqual(fills, 5)


class TerminalOrderHistoryCapTests(unittest.TestCase):
    def test_terminal_orders_capped_live_orders_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            simulator = PaperSimulator({QUOTE: "100000"}, db_path=db_path,
                                       max_history_entries=3)
            for index in range(6):
                execute(simulator, f"fill-{index}", "BUY", MINT, "1", "10")
            rejected_ids = [reject(simulator, f"reject-{index}") for index in range(5)]
            # Live state: two never-executed CREATED orders and one order
            # waiting for market data (execute attempted, rpc unavailable).
            live_ids = []
            for index in range(2):
                live = simulator.create_order(f"live-{index}", "BUY", MINT, "1",
                                              QUOTE, created_at=NOW)
                live_ids.append(live["order_id"])
            waiting = simulator.create_order("waiting-0", "BUY", MINT, "1",
                                             QUOTE, created_at=NOW)
            waited = simulator.execute_order(waiting["order_id"], price(MINT, "10"),
                                             now=NOW, rpc_ok=False)
            self.assertEqual(waited["status"], "WAITING_FOR_MARKET_DATA")
            live_ids.append(waiting["order_id"])
            # A CANCELLED order is terminal too and is the latest one.
            cancelled = simulator.create_order("cancel-0", "BUY", MINT, "1",
                                               QUOTE, created_at=NOW)
            simulator.cancel_order(cancelled["order_id"])

            report = simulator.report()
            self.assertEqual(len(report["fills"]), 3)
            self.assertEqual(len(terminal_orders(report)), 3)
            # The oldest rejected orders were evicted; the latest terminal
            # entries (incl. the cancellation) survive.
            report_ids = [o["order_id"] for o in report["orders"]]
            self.assertNotIn(rejected_ids[0], report_ids)
            self.assertNotIn(rejected_ids[1], report_ids)
            self.assertIn(cancelled["order_id"], report_ids)
            # All live orders are still present — they are uncapped state.
            for order_id in live_ids:
                self.assertIn(order_id, report_ids)
            self.assertEqual(len(report["orders"]), 3 + 3 + 3)

            counts = stored_status_counts(db_path)
            self.assertEqual(counts.get("FILLED"), 3)
            terminal_stored = sum(counts.get(s, 0) for s in TERMINAL)
            self.assertLessEqual(terminal_stored, 3)
            self.assertEqual(counts.get("CREATED"), 3)
            fills, orders = stored_counts(db_path)
            self.assertEqual(fills, 3)
            self.assertEqual(orders, 9)

    def test_restart_counts_persist_and_evicted_rejected_signal_reusable(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            simulator = PaperSimulator({QUOTE: "100000"}, db_path=db_path,
                                       max_history_entries=3)
            execute(simulator, "filled-old", "BUY", MINT, "1", "10")
            for index in range(5):
                execute(simulator, f"fill-{index}", "BUY", MINT, "1", "10")
            for index in range(5):
                reject(simulator, f"reject-{index}")

            reopened = PaperSimulator({QUOTE: "1"}, db_path=db_path,
                                      max_history_entries=3)
            report = reopened.report()
            self.assertEqual(len(report["fills"]), 3)
            self.assertEqual(len(terminal_orders(report)), 3)
            counts = stored_status_counts(db_path)
            self.assertEqual(sum(counts.get(s, 0) for s in TERMINAL), 3)
            # The evicted REJECTED signal was not folded into the permanent
            # evicted-signals set: it is not processed and can be resubmitted.
            self.assertNotIn("reject-0", reopened.processed_signals)
            fresh = reopened.create_order("reject-0", "BUY", MINT, "1", QUOTE,
                                          created_at=NOW)
            self.assertEqual(fresh["status"], "CREATED")
            # But an evicted FILLED signal remains a permanent duplicate.
            duplicate = reopened.create_order("filled-old", "BUY", MINT, "1",
                                              QUOTE, created_at=NOW)
            self.assertEqual(duplicate["status"], "DUPLICATE")

    def test_startup_trim_for_legacy_db_with_excess_terminal_orders(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            simulator = PaperSimulator({QUOTE: "100000"}, db_path=db_path,
                                       max_history_entries=100)
            for index in range(2):
                execute(simulator, f"fill-{index}", "BUY", MINT, "1", "10")
            for index in range(6):
                reject(simulator, f"legacy-reject-{index}")
            self.assertEqual(sum(stored_status_counts(db_path).get(s, 0)
                                 for s in TERMINAL), 6)

            reopened = PaperSimulator({QUOTE: "1"}, db_path=db_path,
                                      max_history_entries=3)
            report = reopened.report()
            self.assertEqual(len(terminal_orders(report)), 3)
            self.assertEqual(len(report["fills"]), 2)
            self.assertEqual(sum(stored_status_counts(db_path).get(s, 0)
                                 for s in TERMINAL), 3)
            signals = [o["signal_id"] for o in terminal_orders(report)]
            self.assertNotIn("legacy-reject-0", signals)
            self.assertIn("legacy-reject-5", signals)

    def test_in_memory_terminal_orders_capped_and_signal_reusable(self):
        simulator = PaperSimulator({QUOTE: "100000"}, max_history_entries=3)
        for index in range(5):
            reject(simulator, f"mem-reject-{index}")
        report = simulator.report()
        self.assertEqual(len(terminal_orders(report)), 3)
        self.assertNotIn("mem-reject-0", simulator.processed_signals)
        fresh = simulator.create_order("mem-reject-0", "BUY", MINT, "1", QUOTE,
                                       created_at=NOW)
        self.assertEqual(fresh["status"], "CREATED")


class AllInBuySizingTests(unittest.TestCase):
    def test_target_notional_buy_debits_exactly_the_target(self):
        simulator = PaperSimulator({QUOTE: "1000"})
        order = simulator.create_order(
            "target-buy", "BUY", MINT, "1", QUOTE, created_at=NOW,
            details={"target_notional_usd": "100"})
        result = simulator.execute_order(order["order_id"], price(MINT, "10"), now=NOW,
                                         slippage_bps=50, fee_bps=10, network_cost="0")
        self.assertEqual(result["status"], "FILLED")
        net = Decimal(result["fill"]["net_quote"])
        self.assertLessEqual(abs(net - Decimal("100")), Decimal("1e-20"))
        self.assertEqual(simulator.balances[QUOTE], Decimal("1000") - net)

    def test_target_notional_buy_with_network_cost_debits_exactly_the_target(self):
        simulator = PaperSimulator({QUOTE: "1000"})
        order = simulator.create_order(
            "target-buy-net", "BUY", MINT, "1", QUOTE, created_at=NOW,
            details={"target_notional_usd": "100"})
        result = simulator.execute_order(order["order_id"], price(MINT, "10"), now=NOW,
                                         slippage_bps=50, fee_bps=10, network_cost="1")
        self.assertEqual(result["status"], "FILLED")
        net = Decimal(result["fill"]["net_quote"])
        self.assertLessEqual(abs(net - Decimal("100")), Decimal("1e-20"))


if __name__ == "__main__":
    unittest.main()
