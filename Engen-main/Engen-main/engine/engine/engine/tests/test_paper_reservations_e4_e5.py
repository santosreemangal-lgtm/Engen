"""Audit 03 E4/E5: SELL base pinning and order reservations.

E4 — a wallet-copy SELL's source fraction must apply to the position the
source SELL referred to (fills from source slots before the SELL's slot,
plus the opening position), pinned on first attempt and persisted, not
to whatever the live balance happens to be on a later retry.

E5 — live (CREATED) orders encumber funds from creation: BUYs reserve
their target_notional_usd (quote mint), SELLs reserve their resolved
quantity (asset mint). Only CREATED orders count toward reserved /
available balances; terminal orders keep their reservation row as
evidence but no longer encumber. A fill may spend its own reservation,
never an earlier order's (first-come-first-served).
"""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from engine.paper_copy_runner import execute_pending_paper_orders, queue_paper_orders
from engine.paper_simulator import PaperSimulator
from engine.pnl import MarketPrice

WALLET = "11111111111111111111111111111111"
ASSET = "TokenMint1111111111111111111111111111111111"
QUOTE = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
NOW = "2026-01-01T00:00:00+00:00"


def price(mint=ASSET, value="4"):
    observed = datetime.now(timezone.utc).isoformat()
    return MarketPrice(
        mint=mint, price=Decimal(value), currency="USD", source="test",
        observed_at=observed, liquidity_usd=Decimal("20000"),
        liquidity_source="test", liquidity_observed_at=observed)


def copy_order(simulator, signal_id, *, side, slot, fraction=None, quantity="1",
               created_at=NOW, target=None):
    details = {"origin": "AUTOMATIC_WALLET_COPY", "source_wallet": WALLET,
               "source_slot": slot, "source_block_time": 1700000000 + slot}
    if fraction is not None:
        details["source_sell_fraction"] = fraction
    if target is not None:
        details["target_notional_usd"] = target
    return simulator.create_order(
        signal_id=signal_id, side=side, asset_mint=ASSET, quantity=quantity,
        quote_mint="USD", created_at=created_at, details=details)


class BuyReservationTests(unittest.TestCase):
    def test_target_buy_reserves_quote_at_create_and_releases_on_fill(self):
        simulator = PaperSimulator(initial_balances={"USD": "1000"})
        order = simulator.create_order(
            "buy-1", "BUY", ASSET, "1", "USD", created_at=NOW,
            details={"target_notional_usd": "100"})
        self.assertEqual(simulator.reserved_balance("USD"), Decimal("100"))
        self.assertEqual(simulator.available_balance("USD"), Decimal("900"))
        report = simulator.report()
        self.assertEqual(report["reserved_balances"]["USD"], "100")
        self.assertEqual(report["available_balances"]["USD"], "900")
        self.assertEqual(len(report["reservations"]), 1)
        self.assertTrue(report["reservations"][0]["active"])

        result = simulator.execute_order(order["order_id"], price(), now=NOW)
        self.assertEqual(result["status"], "FILLED")
        # Terminal: row kept as evidence, no longer counted.
        self.assertEqual(simulator.reserved_balance("USD"), Decimal("0"))
        self.assertEqual(simulator.available_balance("USD"),
                         simulator.balances["USD"])
        reservations = simulator.report()["reservations"]
        self.assertEqual(len(reservations), 1)
        self.assertFalse(reservations[0]["active"])
        self.assertEqual(Decimal(reservations[0]["amount"]), Decimal("100"))

    def test_two_queued_buys_are_not_both_sized_off_the_same_cash(self):
        # E5's headline consequence: with $150 cash and a $100 first BUY
        # queued, a second 100%-of-cash style BUY must be sized/capped
        # against the $50 that remains unreserved, not the full $150.
        simulator = PaperSimulator(initial_balances={"USD": "150"})
        first = simulator.create_order(
            "buy-a", "BUY", ASSET, "1", "USD", created_at=NOW,
            details={"target_notional_usd": "100"})
        self.assertEqual(simulator.available_balance("USD"), Decimal("50"))
        # The second BUY cannot fill while the first reservation stands:
        # it is the later order, so the earlier encumbrance blocks it.
        second = simulator.create_order(
            "buy-b", "BUY", ASSET, "1", "USD", created_at=NOW,
            details={"target_notional_usd": "100"})
        blocked = simulator.execute_order(second["order_id"], price(), now=NOW)
        self.assertEqual(blocked["status"], "REJECTED")
        # Cancelling the first order releases its reservation; a fresh
        # order for the same signal can then fill exactly once.
        simulator.cancel_order(first["order_id"])
        self.assertEqual(simulator.reserved_balance("USD"), Decimal("0"))
        result = simulator.execute_order(
            simulator.create_order(
                "buy-b", "BUY", ASSET, "1", "USD", created_at=NOW,
                details={"target_notional_usd": "100"})["order_id"],
            price(), now=NOW)
        self.assertEqual(result["status"], "FILLED")
        self.assertEqual(simulator.balances["USD"], Decimal("50"))

    def test_reservations_survive_restart_and_terminal_evidence_is_not_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "paper.db"
            simulator = PaperSimulator(
                initial_balances={"USD": "1000"}, db_path=db_path)
            live = simulator.create_order(
                "buy-live", "BUY", ASSET, "1", "USD", created_at=NOW,
                details={"target_notional_usd": "100"})
            done = simulator.create_order(
                "buy-done", "BUY", ASSET, "1", "USD", created_at=NOW,
                details={"target_notional_usd": "200"})
            filled = simulator.execute_order(done["order_id"], price(), now=NOW)
            self.assertEqual(filled["status"], "FILLED")

            reopened = PaperSimulator(db_path=db_path)
            # Only the live order encumbers; the filled order's row is
            # preserved evidence (Rust PR #66 semantics).
            self.assertEqual(reopened.reserved_balance("USD"), Decimal("100"))
            self.assertEqual(reopened.available_balance("USD"),
                             reopened.balances["USD"] - Decimal("100"))
            rows = reopened.report()["reservations"]
            self.assertEqual(len(rows), 2)
            by_id = {row["order_id"]: row for row in rows}
            self.assertTrue(by_id[live["order_id"]]["active"])
            self.assertFalse(by_id[done["order_id"]]["active"])
            with sqlite3.connect(str(db_path)) as db:
                stored = {row[0]: row[2] for row in db.execute(
                    "SELECT order_id,mint,amount FROM simulator_reservations")}
            self.assertEqual(Decimal(stored[live["order_id"]]), Decimal("100"))
            self.assertEqual(Decimal(stored[done["order_id"]]), Decimal("200"))


class SellReservationTests(unittest.TestCase):
    def test_direct_sell_reserves_asset_and_blocks_oversell_by_later_order(self):
        simulator = PaperSimulator(initial_balances={"USD": "0", ASSET: "10"})
        first = simulator.create_order("sell-1", "SELL", ASSET, "8", "USD",
                                       created_at=NOW)
        self.assertEqual(simulator.reserved_balance(ASSET), Decimal("8"))
        self.assertEqual(simulator.available_balance(ASSET), Decimal("2"))
        second = simulator.create_order("sell-2", "SELL", ASSET, "5", "USD",
                                        created_at=NOW)
        # Later order cannot spend the earlier order's encumbered tokens.
        blocked = simulator.execute_order(second["order_id"], price(), now=NOW)
        self.assertEqual(blocked["status"], "REJECTED")
        self.assertIn("Insufficient simulated asset balance", blocked["reason"])
        filled = simulator.execute_order(first["order_id"], price(), now=NOW)
        self.assertEqual(filled["status"], "FILLED")
        self.assertEqual(simulator.balances[ASSET], Decimal("2"))
        self.assertEqual(simulator.reserved_balance(ASSET), Decimal("0"))

    def test_sell_reservation_persists_across_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "paper.db"
            simulator = PaperSimulator(
                initial_balances={"USD": "0", ASSET: "10"}, db_path=db_path)
            simulator.create_order("sell-1", "SELL", ASSET, "4", "USD",
                                   created_at=NOW)
            reopened = PaperSimulator(db_path=db_path)
            self.assertEqual(reopened.reserved_balance(ASSET), Decimal("4"))
            self.assertEqual(reopened.available_balance(ASSET), Decimal("6"))


class SellBasePinningTests(unittest.TestCase):
    def test_later_buy_filling_while_sell_waits_does_not_enlarge_sell(self):
        # E4 headline scenario: SELL (slot 200, fraction 1/2) is attempted
        # while no price is available and gets pinned against the then
        # position of 10. A later source BUY (slot 300) then fills +10.
        # On retry the SELL must still sell 1/2 x 10 = 5, not 1/2 x 20.
        simulator = PaperSimulator(initial_balances={"USD": "1000", ASSET: "10"})
        sell = copy_order(simulator, "sig-sell", side="SELL", slot=200,
                          fraction="0.5")
        outcomes = execute_pending_paper_orders(
            WALLET, simulator, price_provider=lambda mint: None)
        self.assertEqual(outcomes[0]["status"], "WAITING_FOR_MARKET_DATA")
        pinned = simulator.orders[sell["order_id"]]
        self.assertEqual(Decimal(pinned["details"]["eligible_quantity"]),
                         Decimal("10"))
        self.assertEqual(Decimal(pinned["details"]["pinned_base_quantity"]),
                         Decimal("10"))
        self.assertEqual(Decimal(pinned["quantity"]), Decimal("5"))
        # The pinned copy SELL now reserves its resolved quantity (E5).
        self.assertEqual(simulator.reserved_balance(ASSET), Decimal("5"))

        buy = copy_order(simulator, "sig-buy-later", side="BUY", slot=300,
                         quantity="10")
        bought = simulator.execute_order(buy["order_id"], price(), now=NOW)
        self.assertEqual(bought["status"], "FILLED")
        self.assertEqual(simulator.balances[ASSET], Decimal("20"))

        outcomes = execute_pending_paper_orders(WALLET, simulator, price)
        self.assertEqual(outcomes[0]["status"], "FILLED")
        fill = simulator.report()["fills"][-1]
        self.assertEqual(Decimal(fill["quantity"]), Decimal("5"))
        self.assertEqual(simulator.balances[ASSET], Decimal("15"))

    def test_pinned_base_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "paper.db"
            simulator = PaperSimulator(
                initial_balances={"USD": "1000", ASSET: "10"}, db_path=db_path)
            sell = copy_order(simulator, "sig-sell", side="SELL", slot=200,
                              fraction="0.5")
            execute_pending_paper_orders(
                WALLET, simulator, price_provider=lambda mint: None)
            reopened = PaperSimulator(db_path=db_path)
            pinned = reopened.orders[sell["order_id"]]
            self.assertEqual(Decimal(pinned["details"]["eligible_quantity"]),
                             Decimal("10"))
            self.assertEqual(reopened.reserved_balance(ASSET), Decimal("5"))
            outcomes = execute_pending_paper_orders(WALLET, reopened, price)
            self.assertEqual(outcomes[0]["status"], "FILLED")
            self.assertEqual(Decimal(reopened.report()["fills"][0]["quantity"]),
                             Decimal("5"))

    def test_sell_base_excludes_position_from_later_slot_buy_fill(self):
        # Position = opening 10 + BUY fill at slot 300 (10). A SELL whose
        # source slot is 200 referred to the position BEFORE that BUY:
        # its first attempt (already after the BUY filled) must pin the
        # eligible base at 10, not the live 20.
        simulator = PaperSimulator(initial_balances={"USD": "1000", ASSET: "10"})
        buy = copy_order(simulator, "sig-buy-late", side="BUY", slot=300,
                         quantity="10")
        self.assertEqual(
            simulator.execute_order(buy["order_id"], price(), now=NOW)["status"],
            "FILLED")
        self.assertEqual(simulator.balances[ASSET], Decimal("20"))
        copy_order(simulator, "sig-sell", side="SELL", slot=200, fraction="0.5")
        outcomes = execute_pending_paper_orders(WALLET, simulator, price)
        self.assertEqual(outcomes[0]["status"], "FILLED")
        self.assertEqual(Decimal(simulator.report()["fills"][-1]["quantity"]),
                         Decimal("5"))
        self.assertEqual(simulator.balances[ASSET], Decimal("15"))

    def test_two_waiting_sells_reserve_without_overselling(self):
        # Both SELLs wait for market data in the same scan: the 50% SELL
        # pins base 10 -> reserves 5; the 100% SELL pins eligible 10 but
        # its base is reduced by the earlier reservation to 5 -> reserves
        # 5. Total reserved = the whole position, never more.
        simulator = PaperSimulator(initial_balances={"USD": "0", ASSET: "10"})
        copy_order(simulator, "sig-sell-half", side="SELL", slot=100,
                   fraction="0.5")
        copy_order(simulator, "sig-sell-all", side="SELL", slot=200,
                   fraction="1")
        outcomes = execute_pending_paper_orders(
            WALLET, simulator, price_provider=lambda mint: None)
        self.assertEqual([o["status"] for o in outcomes],
                         ["WAITING_FOR_MARKET_DATA"] * 2)
        self.assertEqual(simulator.reserved_balance(ASSET), Decimal("10"))
        self.assertEqual(simulator.available_balance(ASSET), Decimal("0"))

        outcomes = execute_pending_paper_orders(WALLET, simulator, price)
        self.assertEqual([o["status"] for o in outcomes], ["FILLED"] * 2)
        quantities = [Decimal(f["quantity"]) for f in simulator.report()["fills"]]
        self.assertEqual(quantities, [Decimal("5"), Decimal("5")])
        self.assertEqual(simulator.balances[ASSET], Decimal("0"))
        self.assertEqual(simulator.reserved_balance(ASSET), Decimal("0"))


class QueueSizingReservationTests(unittest.TestCase):
    def test_second_buy_in_one_scan_is_sized_off_unreserved_cash(self):
        # queue_paper_orders with a real simulator: the first queued BUY
        # reserves its $10 target immediately, so a SOURCE_PERCENT second
        # BUY in the same scan is sized from the remaining $90, not $100.
        simulator = PaperSimulator(initial_balances={"USD": "100"})

        def candidate(signature):
            return {
                "signature": signature, "status": "success",
                "metadata_complete": True, "signers": [WALLET],
                "signature_observation": {"confirmation_status": "finalized",
                                          "slot": 123, "block_time": 1700000000},
                "trade_signal": {"classification": "BUY_CANDIDATE",
                                 "asset_mints": [ASSET], "quote_mints": [QUOTE]},
                "token_balance_changes": [
                    {"owner": WALLET, "mint": ASSET, "decimals": 6,
                     "delta_amount": "2500000", "pre_amount": "0",
                     "post_amount": "2500000"},
                    {"owner": WALLET, "mint": QUOTE, "decimals": 6,
                     "delta_amount": "-10000000"},
                ],
            }

        queued = queue_paper_orders(
            WALLET, [candidate("sig-1"), candidate("sig-2")], simulator,
            copy_settings={"sizing_mode": "SOURCE_PERCENT", "sizing_value": 10,
                           "max_buy_usd": 1000})
        self.assertEqual(len(queued), 2)
        self.assertEqual(Decimal(queued[0]["target_notional_usd"]), Decimal("10"))
        self.assertEqual(Decimal(queued[1]["target_notional_usd"]), Decimal("9"))
        self.assertEqual(simulator.reserved_balance("USD"), Decimal("19"))


if __name__ == "__main__":
    unittest.main()
