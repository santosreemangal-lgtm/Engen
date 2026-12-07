"""E4 regression: history-cap eviction must not leak slot attribution.

_eviction is FIFO by fill order, not source-slot order. Before this fix,
``_eligible_sell_base`` reconstructed slot attribution from retained
fills only, so an evicted fill's quantity folded into the "opening /
unattributed" bucket, which is treated as predating every source slot.
A later-slot BUY that happened to fill early could therefore be evicted
first and leak into an earlier SELL's eligible base — the E4 bug
resurfacing via eviction (monitor reproduction, Round 5 W7 review).

Fix: evicted fills fold into a persisted per-(mint, slot, side)
slot-attribution aggregate on the simulator, consulted by
``_eligible_sell_base`` exactly like retained fills.

Monitor scenario (max_history_entries=2, initial USD 10000, price 1):
  1. BUY slot 300 qty 10 -> FILLED
  2. BUY slot 100 qty 10 -> FILLED (balance 20)
  3. filler BUY on another mint -> FILLED, evicting the slot-300 fill
  4. SELL slot 200 fraction 1.0 -> pinned eligible must be 10, not 20,
     and it must sell 10, leaving the slot-300 tokens untouched.
"""
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from engine.paper_copy_runner import execute_pending_paper_orders
from engine.paper_simulator import PaperSimulator
from engine.pnl import MarketPrice

WALLET = "11111111111111111111111111111111"
ASSET = "TokenMint1111111111111111111111111111111111"
OTHER = "OtherMint11111111111111111111111111111111111"
NOW = "2026-01-01T00:00:00+00:00"


def price(mint=ASSET, value="1"):
    observed = datetime.now(timezone.utc).isoformat()
    return MarketPrice(
        mint=mint, price=Decimal(value), currency="USD", source="test",
        observed_at=observed, liquidity_usd=Decimal("20000"),
        liquidity_source="test", liquidity_observed_at=observed)


def copy_order(simulator, signal_id, *, side, slot, mint=ASSET,
               fraction=None, quantity="10"):
    details = {"origin": "AUTOMATIC_WALLET_COPY", "source_wallet": WALLET,
               "source_slot": slot, "source_block_time": 1700000000 + slot}
    if fraction is not None:
        details["source_sell_fraction"] = fraction
    return simulator.create_order(
        signal_id=signal_id, side=side, asset_mint=mint, quantity=quantity,
        quote_mint="USD", created_at=NOW, details=details)


def run_monitor_scenario(simulator):
    """Steps 1-3 of the monitor reproduction; returns the BUY orders."""
    buy_late = copy_order(simulator, "sig-buy-300", side="BUY", slot=300)
    result = simulator.execute_order(buy_late["order_id"], price(), now=NOW)
    assert result["status"] == "FILLED", result
    buy_early = copy_order(simulator, "sig-buy-100", side="BUY", slot=100)
    result = simulator.execute_order(buy_early["order_id"], price(), now=NOW)
    assert result["status"] == "FILLED", result
    assert simulator.balances[ASSET] == Decimal("20")
    filler = copy_order(simulator, "sig-filler", side="BUY", slot=50,
                        mint=OTHER)
    result = simulator.execute_order(
        filler["order_id"], price(mint=OTHER), now=NOW)
    assert result["status"] == "FILLED", result
    return buy_late, buy_early, filler


def attempt_sell(simulator):
    sell = copy_order(simulator, "sig-sell-200", side="SELL", slot=200,
                      fraction="1")
    outcomes = execute_pending_paper_orders(
        WALLET, simulator, price_provider=lambda mint: price(mint=mint))
    assert outcomes[0]["status"] == "FILLED", outcomes
    return sell


class EvictedSlotAttributionTests(unittest.TestCase):
    def test_evicted_later_slot_buy_does_not_leak_into_earlier_sell(self):
        with tempfile.TemporaryDirectory() as tmp:
            simulator = PaperSimulator(
                initial_balances={"USD": "10000"},
                db_path=Path(tmp) / "paper.db", max_history_entries=2)
            buy_late, buy_early, _filler = run_monitor_scenario(simulator)
            # The cap evicted the OLDEST fill (slot 300, filled first),
            # not the earliest slot: only 2 fills remain and the slot-300
            # fill is gone, but its attribution survives in the aggregate.
            self.assertEqual(len(simulator.fills), 2)
            retained_order_ids = {f["order_id"] for f in simulator.fills}
            self.assertNotIn(buy_late["order_id"], retained_order_ids)
            self.assertIn(buy_early["order_id"], retained_order_ids)
            self.assertEqual(
                {(slot, side): qty
                 for slot, side, qty in simulator.slot_attribution(ASSET)},
                {(300, "BUY"): Decimal("10")})

            sell = attempt_sell(simulator)
            pinned = simulator.orders[sell["order_id"]]
            # Only the slot-100 BUY predates slot 200: base is 10, not 20.
            self.assertEqual(Decimal(pinned["details"]["eligible_quantity"]),
                             Decimal("10"))
            self.assertEqual(Decimal(pinned["details"]["pinned_base_quantity"]),
                             Decimal("10"))
            sell_fills = [f for f in simulator.fills
                          if f["order_id"] == sell["order_id"]]
            self.assertEqual(len(sell_fills), 1)
            self.assertEqual(Decimal(sell_fills[0]["quantity"]), Decimal("10"))
            # The slot-300 tokens are still held, unsold.
            self.assertEqual(simulator.balances[ASSET], Decimal("10"))

    def test_slot_attribution_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "paper.db"
            simulator = PaperSimulator(
                initial_balances={"USD": "10000"}, db_path=db_path,
                max_history_entries=2)
            run_monitor_scenario(simulator)

            reopened = PaperSimulator(db_path=db_path, max_history_entries=2)
            self.assertEqual(
                {(slot, side): qty
                 for slot, side, qty in reopened.slot_attribution(ASSET)},
                {(300, "BUY"): Decimal("10")})
            sell = attempt_sell(reopened)
            pinned = reopened.orders[sell["order_id"]]
            self.assertEqual(Decimal(pinned["details"]["eligible_quantity"]),
                             Decimal("10"))
            self.assertEqual(reopened.balances[ASSET], Decimal("10"))

    def test_evicted_later_slot_buy_does_not_leak_in_memory_mode(self):
        # Same scenario without a database: the in-memory trim path must
        # fold attribution too.
        simulator = PaperSimulator(
            initial_balances={"USD": "10000"}, max_history_entries=2)
        run_monitor_scenario(simulator)
        self.assertEqual(
            {(slot, side): qty
             for slot, side, qty in simulator.slot_attribution(ASSET)},
            {(300, "BUY"): Decimal("10")})
        sell = attempt_sell(simulator)
        pinned = simulator.orders[sell["order_id"]]
        self.assertEqual(Decimal(pinned["details"]["eligible_quantity"]),
                         Decimal("10"))
        self.assertEqual(simulator.balances[ASSET], Decimal("10"))

    def test_evicted_prior_slot_buy_still_counts_toward_sell_base(self):
        # Attribution must preserve prior-slot fills too, not just exclude
        # later ones: opening 5 + BUY slot 100 qty 10 (evicted) + BUY
        # slot 300 qty 10 (retained) = balance 25; a slot-200 SELL of
        # fraction 1.0 may sell the opening 5 + the slot-100 10 = 15.
        simulator = PaperSimulator(
            initial_balances={"USD": "10000", ASSET: "5"},
            max_history_entries=2)
        buy_early = copy_order(simulator, "sig-buy-100", side="BUY", slot=100)
        self.assertEqual(
            simulator.execute_order(buy_early["order_id"], price(),
                                    now=NOW)["status"], "FILLED")
        buy_late = copy_order(simulator, "sig-buy-300", side="BUY", slot=300)
        self.assertEqual(
            simulator.execute_order(buy_late["order_id"], price(),
                                    now=NOW)["status"], "FILLED")
        filler = copy_order(simulator, "sig-filler", side="BUY", slot=50,
                            mint=OTHER)
        self.assertEqual(
            simulator.execute_order(filler["order_id"], price(mint=OTHER),
                                    now=NOW)["status"], "FILLED")
        self.assertEqual(simulator.balances[ASSET], Decimal("25"))
        self.assertEqual(
            {(slot, side): qty
             for slot, side, qty in simulator.slot_attribution(ASSET)},
            {(100, "BUY"): Decimal("10")})

        sell = attempt_sell(simulator)
        pinned = simulator.orders[sell["order_id"]]
        self.assertEqual(Decimal(pinned["details"]["eligible_quantity"]),
                         Decimal("15"))
        self.assertEqual(simulator.balances[ASSET], Decimal("10"))


if __name__ == "__main__":
    unittest.main()
