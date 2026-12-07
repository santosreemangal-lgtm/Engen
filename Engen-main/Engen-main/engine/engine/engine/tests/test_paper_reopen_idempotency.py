"""Reopen/retry idempotency and exact-conservation tests for the paper engine.

These mirror, for the Python engine, the guarantees asserted for the Rust
engine in draft PRs #69/#70:

* retrying the same signal/order after the ledger is reopened (a new
  ``PaperSimulator``/``PaperTrader`` instance on the same SQLite file) must
  not create a duplicate fill/trade;
* a proportional SELL of 50% followed by a SELL of 100% of the remainder must
  conserve the exact persisted BUY quantity (Decimal exactness, no float),
  leaving a zero asset balance, and the rebuilt P&L ledger after reopen must
  be unchanged with realized P&L equal to a hand-computed value.

Paper/demo only: no RPC, signing, or broadcasting is involved.
"""
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from engine.pnl import MarketPrice
from engine.paper_simulator import PaperSimulator
from engine.paper_trader import PaperTrader


NOW = "2026-10-26T12:00:00Z"
MINT = "TOKEN_A"
QUOTE = "USD_STABLE"


def price(value, timestamp=NOW):
    """A fresh injected price, following test_phase8_pnl_simulation fixtures."""
    return MarketPrice(
        MINT, Decimal(value), "USD", "test-price-feed", timestamp,
        liquidity_usd=Decimal("50000"),
        liquidity_source="test-liquidity-feed",
        liquidity_observed_at=timestamp,
    )


def execute(simulator, order, value):
    """Execute with zero slippage/fees/network cost for exact hand maths."""
    return simulator.execute_order(
        order["order_id"], price(value), now=NOW,
        slippage_bps=0, fee_bps=0, network_cost="0",
    )


class PaperSimulatorReopenIdempotencyTests(unittest.TestCase):
    def test_retry_same_signal_and_order_after_reopen_fills_exactly_once(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            simulator = PaperSimulator({QUOTE: "1000"}, db_path=db_path)
            order = simulator.create_order(
                "buy-signal-1", "BUY", MINT, "2", QUOTE, created_at=NOW)
            result = execute(simulator, order, "10")
            self.assertEqual(result["status"], "FILLED")
            self.assertEqual(len(simulator.fills), 1)
            balances_before = dict(simulator.balances)
            # Hand check: 2 units at price 10, no costs -> quote 1000 - 20.
            self.assertEqual(balances_before, {QUOTE: Decimal("980"),
                                               MINT: Decimal("2")})

            # "Close" and reopen: a brand-new instance on the same db file.
            # A different constructor balance must not reseed persisted state.
            reopened = PaperSimulator({QUOTE: "999"}, db_path=db_path)
            self.assertEqual(reopened.balances, balances_before)
            self.assertEqual(len(reopened.fills), 1)
            self.assertEqual(len(reopened.orders), 1)

            # Retry the same signal: deduplicated, no new order.
            duplicate = reopened.create_order(
                "buy-signal-1", "BUY", MINT, "2", QUOTE, created_at=NOW)
            self.assertEqual(duplicate["status"], "DUPLICATE")
            self.assertEqual(len(reopened.orders), 1)

            # Retry executing the already-filled order itself: rejected,
            # and crucially no second fill is persisted.
            retry = execute(reopened, order, "10")
            self.assertEqual(retry["status"], "REJECTED")

            self.assertEqual(len(reopened.fills), 1)
            self.assertEqual(reopened.balances, balances_before)

            # A second reopen still sees exactly one fill and same balances.
            reopened_again = PaperSimulator({QUOTE: "1"}, db_path=db_path)
            self.assertEqual(len(reopened_again.fills), 1)
            self.assertEqual(len(reopened_again.orders), 1)
            self.assertEqual(reopened_again.balances, balances_before)

    def test_proportional_sells_conserve_buy_quantity_and_pnl_after_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            simulator = PaperSimulator({QUOTE: "10000"}, db_path=db_path)

            # BUY Q = 3.333 at 10, no costs: cash cost / cost basis = 33.33.
            buy_quantity = Decimal("3.333")
            buy = simulator.create_order(
                "buy-1", "BUY", MINT, str(buy_quantity), QUOTE, created_at=NOW)
            buy_result = execute(simulator, buy, "10")
            self.assertEqual(buy_result["status"], "FILLED")
            persisted_quantity = Decimal(buy_result["fill"]["quantity"])
            self.assertEqual(persisted_quantity, buy_quantity)
            self.assertEqual(simulator.balances[MINT], buy_quantity)

            # SELL 50% of the persisted BUY quantity at a fresh price of 12.
            first_sell_quantity = persisted_quantity * Decimal("0.5")
            self.assertEqual(first_sell_quantity, Decimal("1.6665"))
            sell_1 = simulator.create_order(
                "sell-1", "SELL", MINT, str(first_sell_quantity), QUOTE,
                created_at=NOW)
            sell_1_result = execute(simulator, sell_1, "12")
            self.assertEqual(sell_1_result["status"], "FILLED")

            # SELL 100% of the remainder (the live persisted balance) at 15.
            remainder = simulator.balances[MINT]
            self.assertEqual(remainder, buy_quantity - first_sell_quantity)
            sell_2 = simulator.create_order(
                "sell-2", "SELL", MINT, str(remainder), QUOTE, created_at=NOW)
            sell_2_result = execute(simulator, sell_2, "15")
            self.assertEqual(sell_2_result["status"], "FILLED")

            # Exact conservation: string/Decimal quantities, never float.
            sold_total = (Decimal(sell_1_result["fill"]["quantity"])
                          + Decimal(sell_2_result["fill"]["quantity"]))
            # Exact Decimal equality (no float anywhere). The persisted fill
            # quantity strings themselves are also checked verbatim; note a
            # Decimal sum may carry a trailing zero (3.3330 == 3.333 exactly).
            self.assertEqual(sold_total, persisted_quantity)
            self.assertEqual(
                [sell_1_result["fill"]["quantity"],
                 sell_2_result["fill"]["quantity"]],
                ["1.6665", "1.6665"])
            self.assertEqual(simulator.balances[MINT], Decimal("0"))

            # Hand-computed realized P&L (average cost, no fees/costs):
            #   basis per unit = 10.
            #   Sell 1: 1.6665 * 12 - 1.6665 * 10 = 19.998 - 16.665 = 3.333
            #   Sell 2: 1.6665 * 15 - 1.6665 * 10 = 24.9975 - 16.665 = 8.3325
            #   Total realized = 11.6655
            #   Final quote = 10000 - 33.33 + 19.998 + 24.9975 = 10011.6655
            expected_realized = Decimal("11.6655")
            summary_before = simulator.pnl_summary()
            self.assertEqual(
                Decimal(summary_before["realized_by_mint"][MINT]["pnl"]),
                expected_realized)
            self.assertEqual(summary_before["realized_by_mint"][MINT]["status"],
                             "calculated")
            self.assertEqual(simulator.balances[QUOTE], Decimal("10011.6655"))
            fills_before = [dict(fill) for fill in simulator.fills]
            events_before = [dict(event) for event in simulator.pnl_events]
            self.assertEqual(len(fills_before), 3)

            # After reopen, the rebuilt ledger must be identical: same fills,
            # same P&L events/summary, same (zero) asset balance.
            reopened = PaperSimulator({QUOTE: "1"}, db_path=db_path)
            self.assertEqual([dict(fill) for fill in reopened.fills],
                             fills_before)
            self.assertEqual([dict(event) for event in reopened.pnl_events],
                             events_before)
            self.assertEqual(reopened.pnl_summary(), summary_before)
            self.assertEqual(
                Decimal(reopened.pnl_summary()["realized_by_mint"][MINT]["pnl"]),
                expected_realized)
            self.assertEqual(reopened.balances[MINT], Decimal("0"))
            self.assertEqual(reopened.balances[QUOTE], Decimal("10011.6655"))
            position = reopened.pnl_ledger.snapshot(MINT)
            self.assertEqual(Decimal(position["quantity"]), Decimal("0"))
            self.assertEqual(Decimal(position["cost_basis"]), Decimal("0"))


class PaperSimulatorStaleInstanceTests(unittest.TestCase):
    """D1: two instances on one db_path, second built before the first
    writes (the crash-recovery overlap case). The DB must be authoritative:
    no IntegrityError crash, and no silent loss of a fill's balance effect.
    """

    def test_stale_instance_duplicate_signal_returns_duplicate_not_crash(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            first = PaperSimulator({QUOTE: "1000"}, db_path=db_path)
            # Constructed BEFORE first writes: its snapshot is stale and
            # does not contain the shared signal.
            stale = PaperSimulator({QUOTE: "1000"}, db_path=db_path)
            order = first.create_order(
                "sig-shared", "BUY", MINT, "1", QUOTE, created_at=NOW)
            self.assertEqual(execute(first, order, "10")["status"], "FILLED")

            # Previously raised sqlite3.IntegrityError: UNIQUE constraint
            # failed: simulated_orders.signal_id.
            duplicate = stale.create_order(
                "sig-shared", "BUY", MINT, "1", QUOTE, created_at=NOW)
            self.assertEqual(duplicate,
                             {"status": "DUPLICATE", "signal_id": "sig-shared"})
            self.assertEqual(len(stale.fills), 1)

            reopened = PaperSimulator({QUOTE: "1"}, db_path=db_path)
            self.assertEqual(len(reopened.orders), 1)
            self.assertEqual(len(reopened.fills), 1)
            self.assertEqual(reopened.balances,
                             {QUOTE: Decimal("990"), MINT: Decimal("1")})

    def test_stale_instance_different_signal_fill_preserves_all_fill_effects(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            first = PaperSimulator({QUOTE: "1000"}, db_path=db_path)
            stale = PaperSimulator({QUOTE: "1000"}, db_path=db_path)
            order = first.create_order(
                "sig-shared", "BUY", MINT, "1", QUOTE, created_at=NOW)
            self.assertEqual(execute(first, order, "10")["status"], "FILLED")

            # The stale instance fills a DIFFERENT signal from its stale
            # snapshot (quote 1000 / asset 0). Previously its _persist
            # overwrote the DB balances with that stale dict, silently
            # erasing the first fill: reopened balances were quote 990 /
            # asset 1 while the two persisted fills imply 980 / 2.
            stale_order = stale.create_order(
                "sig-stale", "BUY", MINT, "1", QUOTE, created_at=NOW)
            result = execute(stale, stale_order, "10")
            self.assertEqual(result["status"], "FILLED")

            # The filling instance's own in-memory state must end up
            # consistent with the DB: both fills, combined balances.
            self.assertEqual(len(stale.fills), 2)
            self.assertEqual(stale.balances,
                             {QUOTE: Decimal("980"), MINT: Decimal("2")})

            reopened = PaperSimulator({QUOTE: "1"}, db_path=db_path)
            self.assertEqual(len(reopened.fills), 2)
            self.assertEqual(reopened.balances,
                             {QUOTE: Decimal("980"), MINT: Decimal("2")})


class PaperSimulatorRejectedSignalReactivationTests(unittest.TestCase):
    """D2 policy: a terminal REJECTED (or CANCELLED) order does not
    permanently consume its signal_id. create_order with the same
    signal_id reactivates the same persisted row to CREATED, and
    execute_order can then fill it exactly once.
    """

    def test_rejected_signal_reactivates_after_funding_and_fills_once(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            simulator = PaperSimulator({QUOTE: "5"}, db_path=db_path)
            order = simulator.create_order(
                "sig-rej", "BUY", MINT, "1", QUOTE, created_at=NOW)
            rejected = execute(simulator, order, "10")
            self.assertEqual(rejected["status"], "REJECTED")
            self.assertEqual(len(simulator.fills), 0)

            simulator.add_virtual_balance(QUOTE, "1000")
            reactivated = simulator.create_order(
                "sig-rej", "BUY", MINT, "1", QUOTE, created_at=NOW)
            # Same persisted row reactivated, not a duplicate and not a
            # second order.
            self.assertEqual(reactivated["status"], "CREATED")
            self.assertEqual(reactivated["order_id"], order["order_id"])
            self.assertEqual(len(simulator.orders), 1)

            filled = execute(simulator, reactivated, "10")
            self.assertEqual(filled["status"], "FILLED")
            self.assertEqual(len(simulator.fills), 1)
            # 5 + 1000 funded - 10 fill cost; exactly one fill's effect.
            self.assertEqual(simulator.balances,
                             {QUOTE: Decimal("995"), MINT: Decimal("1")})

            # Exactly once: the filled signal is a duplicate again and
            # re-executing the order adds no second fill.
            self.assertEqual(
                simulator.create_order(
                    "sig-rej", "BUY", MINT, "1", QUOTE, created_at=NOW)["status"],
                "DUPLICATE")
            self.assertEqual(execute(simulator, reactivated, "10")["status"],
                             "REJECTED")
            self.assertEqual(len(simulator.fills), 1)

    def test_rejected_signal_reactivates_after_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            simulator = PaperSimulator({QUOTE: "5"}, db_path=db_path)
            order = simulator.create_order(
                "sig-rej", "BUY", MINT, "1", QUOTE, created_at=NOW)
            self.assertEqual(execute(simulator, order, "10")["status"],
                             "REJECTED")
            simulator.add_virtual_balance(QUOTE, "1000")

            # The rejection happened before this restart: the reopened
            # instance must still treat the signal as retryable, not as a
            # permanent duplicate (the pre-fix behaviour: retry by order
            # said REJECTED, retry by signal said DUPLICATE, 0 fills).
            reopened = PaperSimulator({QUOTE: "1"}, db_path=db_path)
            reactivated = reopened.create_order(
                "sig-rej", "BUY", MINT, "1", QUOTE, created_at=NOW)
            self.assertEqual(reactivated["status"], "CREATED")
            self.assertEqual(reactivated["order_id"], order["order_id"])
            self.assertEqual(len(reopened.orders), 1)

            filled = execute(reopened, reactivated, "10")
            self.assertEqual(filled["status"], "FILLED")
            self.assertEqual(len(reopened.fills), 1)
            self.assertEqual(reopened.balances,
                             {QUOTE: Decimal("995"), MINT: Decimal("1")})

            reopened_again = PaperSimulator({QUOTE: "1"}, db_path=db_path)
            self.assertEqual(len(reopened_again.fills), 1)
            self.assertEqual(reopened_again.balances,
                             {QUOTE: Decimal("995"), MINT: Decimal("1")})
            self.assertEqual(
                reopened_again.create_order(
                    "sig-rej", "BUY", MINT, "1", QUOTE, created_at=NOW)["status"],
                "DUPLICATE")

    def test_cancelled_signal_reactivates_and_fills_once(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            simulator = PaperSimulator({QUOTE: "1000"}, db_path=db_path)
            order = simulator.create_order(
                "sig-cancel", "BUY", MINT, "1", QUOTE, created_at=NOW)
            self.assertEqual(simulator.cancel_order(order["order_id"])["status"],
                             "CANCELLED")
            reactivated = simulator.create_order(
                "sig-cancel", "BUY", MINT, "1", QUOTE, created_at=NOW)
            self.assertEqual(reactivated["status"], "CREATED")
            self.assertEqual(reactivated["order_id"], order["order_id"])
            self.assertEqual(execute(simulator, reactivated, "10")["status"],
                             "FILLED")
            self.assertEqual(len(simulator.fills), 1)


class PaperSimulatorStaleTerminalStateTests(unittest.TestCase):
    """Round-3 follow-up: a stale instance must never overwrite a terminal
    persisted status (FILLED/CANCELLED/REJECTED) it did not set — the
    _persist terminal check covers every terminal status, not just
    FILLED — and set_initial_virtual_balance's after-a-fill guard is
    enforced against the database, not a stale in-memory snapshot.
    """

    def test_stale_fill_of_cancelled_order_rejected_and_stays_cancelled(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            first = PaperSimulator({QUOTE: "1000"}, db_path=db_path)
            order = first.create_order(
                "sig-3c", "BUY", MINT, "1", QUOTE, created_at=NOW)
            # Refreshed instance (sees the order) cancels it in the DB.
            second = PaperSimulator({QUOTE: "1000"}, db_path=db_path)
            cancelled = second.cancel_order(order["order_id"])
            self.assertEqual(cancelled["status"], "CANCELLED")

            # The stale creator executes: previously this silently undid
            # the cancellation and filled the order, moving balances.
            result = execute(first, order, "10")
            self.assertEqual(result["status"], "REJECTED")
            self.assertEqual(first.orders[order["order_id"]]["status"],
                             "CANCELLED")
            self.assertEqual(len(first.fills), 0)
            self.assertEqual(first.balances, {QUOTE: Decimal("1000")})

            reopened = PaperSimulator({QUOTE: "1"}, db_path=db_path)
            self.assertEqual(reopened.orders[order["order_id"]]["status"],
                             "CANCELLED")
            self.assertEqual(len(reopened.fills), 0)
            self.assertEqual(reopened.balances, {QUOTE: Decimal("1000")})

    def test_stale_fill_of_db_rejected_order_rejected_and_stays_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            first = PaperSimulator({QUOTE: "100"}, db_path=db_path)
            order = first.create_order(
                "sig-3e", "BUY", MINT, "1", QUOTE, created_at=NOW)
            # A refreshed instance's execution is terminally REJECTED in
            # the DB: price 10 + network cost 1000 exceeds the quote 100.
            second = PaperSimulator({QUOTE: "100"}, db_path=db_path)
            rejected = second.execute_order(
                order["order_id"], price("10"), now=NOW,
                slippage_bps=0, fee_bps=0, network_cost="1000")
            self.assertEqual(rejected["status"], "REJECTED")

            # The stale creator executes with cheaper inputs (net 10 <=
            # 100): previously a terminally rejected order was filled.
            result = execute(first, order, "10")
            self.assertEqual(result["status"], "REJECTED")
            self.assertEqual(first.orders[order["order_id"]]["status"],
                             "REJECTED")
            self.assertEqual(len(first.fills), 0)
            self.assertEqual(first.balances, {QUOTE: Decimal("100")})

            reopened = PaperSimulator({QUOTE: "1"}, db_path=db_path)
            self.assertEqual(reopened.orders[order["order_id"]]["status"],
                             "REJECTED")
            self.assertEqual(len(reopened.fills), 0)
            self.assertEqual(reopened.balances, {QUOTE: Decimal("100")})

    def test_stale_wait_on_db_rejected_order_does_not_resurrect_it(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            first = PaperSimulator({QUOTE: "100"}, db_path=db_path)
            order = first.create_order(
                "sig-3f", "BUY", MINT, "1", QUOTE, created_at=NOW)
            second = PaperSimulator({QUOTE: "100"}, db_path=db_path)
            rejected = second.execute_order(
                order["order_id"], price("10"), now=NOW,
                slippage_bps=0, fee_bps=0, network_cost="1000")
            self.assertEqual(rejected["status"], "REJECTED")

            # Stale price data routes the stale creator through _wait:
            # previously that flipped the DB-REJECTED order back to
            # CREATED without going through create_order reactivation.
            stale_price = price("10", timestamp="2026-10-26T10:00:00Z")
            result = first.execute_order(
                order["order_id"], stale_price, now=NOW,
                slippage_bps=0, fee_bps=0, network_cost="0")
            self.assertEqual(result["status"], "REJECTED")
            self.assertEqual(first.orders[order["order_id"]]["status"],
                             "REJECTED")
            self.assertEqual(len(first.fills), 0)

            reopened = PaperSimulator({QUOTE: "1"}, db_path=db_path)
            self.assertEqual(reopened.orders[order["order_id"]]["status"],
                             "REJECTED")
            self.assertEqual(len(reopened.fills), 0)
            self.assertEqual(reopened.balances, {QUOTE: Decimal("100")})

    def test_stale_cancel_of_db_filled_order_does_not_change_it(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            first = PaperSimulator({QUOTE: "1000"}, db_path=db_path)
            order = first.create_order(
                "sig-stale-cancel", "BUY", MINT, "1", QUOTE, created_at=NOW)
            # Constructed after the create (sees CREATED) but before the
            # fill: its snapshot is stale once the fill lands.
            stale = PaperSimulator({QUOTE: "1000"}, db_path=db_path)
            self.assertEqual(execute(first, order, "10")["status"], "FILLED")

            result = stale.cancel_order(order["order_id"])
            self.assertEqual(result["status"], "REJECTED")
            self.assertEqual(stale.orders[order["order_id"]]["status"],
                             "FILLED")

            reopened = PaperSimulator({QUOTE: "1"}, db_path=db_path)
            self.assertEqual(reopened.orders[order["order_id"]]["status"],
                             "FILLED")
            self.assertEqual(len(reopened.fills), 1)
            self.assertEqual(reopened.balances,
                             {QUOTE: Decimal("990"), MINT: Decimal("1")})

    def test_stale_instance_cannot_set_initial_balance_after_other_fill(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "simulator.db"
            first = PaperSimulator({QUOTE: "1000"}, db_path=db_path)
            # Constructed BEFORE first fills: its in-memory orders are
            # stale, so an in-memory "any FILLED" guard cannot see the
            # fill. Previously set_initial_virtual_balance persisted
            # 7777 anyway, rebasing the P&L history.
            stale = PaperSimulator({QUOTE: "1000"}, db_path=db_path)
            order = first.create_order(
                "sig-init-guard", "BUY", MINT, "1", QUOTE, created_at=NOW)
            self.assertEqual(execute(first, order, "10")["status"], "FILLED")

            with self.assertRaisesRegex(
                    ValueError, "after a paper order has filled"):
                stale.set_initial_virtual_balance("7777")

            # The fresh value was not persisted and no initial balance
            # was recorded; balances still reflect exactly the one fill.
            reopened = PaperSimulator({QUOTE: "1"}, db_path=db_path)
            self.assertIsNone(reopened.report()["initial_balance"])
            self.assertEqual(len(reopened.fills), 1)
            self.assertEqual(reopened.balances,
                             {QUOTE: Decimal("990"), MINT: Decimal("1")})


class PaperTraderReopenIdempotencyTests(unittest.TestCase):
    def make_result(self):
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

    def test_same_signature_once_in_run_and_once_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "paper.db"
            trader = PaperTrader({"USDC": 10}, db_path=db_path)
            transaction = self.make_result()

            first = trader.process(transaction)
            self.assertEqual(first["status"], "PAPER_FILLED")
            balances_after_first = trader.get_balances()
            self.assertEqual(balances_after_first,
                             {"USDC": "9", "TOKEN_A": "5"})
            self.assertEqual(len(trader.trades), 1)

            # Same signature again in the same run: duplicate, nothing moves.
            duplicate = trader.process(transaction)
            self.assertEqual(duplicate["status"], "DUPLICATE")
            self.assertEqual(len(trader.trades), 1)
            self.assertEqual(trader.get_balances(), balances_after_first)

            # Restart: a new instance on the same db must not reseed balances
            # and must still recognise the signature as already processed.
            restarted = PaperTrader({"USDC": 999}, db_path=db_path)
            self.assertEqual(restarted.get_balances(), balances_after_first)
            self.assertEqual(len(restarted.trades), 1)

            after_restart = restarted.process(transaction)
            self.assertEqual(after_restart["status"], "DUPLICATE")
            self.assertEqual(len(restarted.trades), 1)
            self.assertEqual(restarted.get_balances(), balances_after_first)

            # One more reopen confirms the ledger still holds exactly one trade.
            reopened_again = PaperTrader({"USDC": 1}, db_path=db_path)
            self.assertEqual(len(reopened_again.trades), 1)
            self.assertEqual(reopened_again.get_balances(),
                             balances_after_first)


if __name__ == "__main__":
    unittest.main()
