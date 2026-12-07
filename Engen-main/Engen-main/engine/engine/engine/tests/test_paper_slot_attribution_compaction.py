"""Slot-attribution aggregate growth bound (Round 6, W11).

W7b folded evicted fills into a persisted per-(mint, slot, side)
aggregate so E4 eligible-SELL-base attribution survives the 100-entry
history cap, but one row per distinct evicted slot grew unbounded.

Fix: per mint, at most MAX_SLOT_ATTRIBUTION_ROWS_PER_MINT rows; beyond
that the oldest rows compact into one prefix bucket per side — merged
BUYs at the maximum merged BUY slot, merged SELLs at the minimum merged
SELL slot. Per-side totals are conserved Decimal-exactly, the compacted
prior net never exceeds the exact prior net for any SELL slot (so the
W7 later-slot-BUY leak cannot reappear), and it is exact for SELL slots
beyond every compacted slot (the realistic monotonic-slot future). A
very-late SELL landing strictly inside the compacted prefix may pin a
smaller, conservative base. These tests pin all of that, using a small
patched cap so compaction triggers without thousands of fills.
"""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from unittest import mock

import engine.paper_simulator as paper_simulator
from engine.paper_copy_runner import _eligible_sell_base, execute_pending_paper_orders
from engine.paper_simulator import PaperSimulator
from engine.pnl import MarketPrice

WALLET = "11111111111111111111111111111111"
ASSET = "TokenMint1111111111111111111111111111111111"
OTHER = "OtherMint11111111111111111111111111111111"
NOW = "2026-01-01T00:00:00+00:00"
SMALL_CAP = 8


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


def fill_buy(simulator, signal_id, slot, quantity, mint=ASSET):
    order = copy_order(simulator, signal_id, side="BUY", slot=slot,
                       mint=mint, quantity=quantity)
    result = simulator.execute_order(
        order["order_id"], price(mint=mint), now=NOW)
    assert result["status"] == "FILLED", result
    return order


def side_total(rows, side):
    # Fraction: exact regardless of Decimal context precision (unary
    # negation / addition of >28-digit Decimals would round).
    return sum(Fraction(qty) for _slot, row_side, qty in rows
               if row_side == side)


def prior_net(attribution, sell_slot):
    return sum(Fraction(qty) if side == "BUY" else -Fraction(qty)
               for (_mint, slot, side), qty in attribution.items()
               if slot < sell_slot)


class CompactionHelperTests(unittest.TestCase):
    def test_compaction_bounds_conserves_and_never_overstates_prior(self):
        # High-precision quantities (28-digit repeating decimals) so a
        # plain Decimal sum would round the bucket totals.
        attribution = {}
        for i, slot in enumerate(range(100, 140)):
            side = "SELL" if i % 3 == 0 else "BUY"
            attribution[(ASSET, slot, side)] = Decimal(i + 1) / Decimal(3)
        original = dict(attribution)
        with mock.patch.object(paper_simulator,
                               "MAX_SLOT_ATTRIBUTION_ROWS_PER_MINT",
                               SMALL_CAP):
            changed = PaperSimulator._compact_slot_attribution(attribution)
        self.assertEqual(changed, {ASSET})
        self.assertLessEqual(len(attribution), SMALL_CAP)
        rows = [(slot, side, qty)
                for (_mint, slot, side), qty in attribution.items()]
        original_rows = [(slot, side, qty)
                         for (_mint, slot, side), qty in original.items()]
        for side in ("BUY", "SELL"):
            self.assertEqual(side_total(rows, side),
                             side_total(original_rows, side))
        # Never overstates the prior net for ANY sell slot (no W7 leak),
        # and exact beyond the compacted prefix / at-or-before its start.
        for sell_slot in range(90, 151):
            self.assertLessEqual(prior_net(attribution, sell_slot),
                                 prior_net(original, sell_slot),
                                 f"sell_slot={sell_slot}")
        self.assertEqual(prior_net(attribution, 141),
                         prior_net(original, 141))
        self.assertEqual(prior_net(attribution, 100),
                         prior_net(original, 100))
        # The newest slots stay exact/uncompacted.
        for slot in (137, 138, 139):
            self.assertTrue(any(
                key[1] == slot and attribution[key] == original[key]
                for key in attribution if key[1] == slot))

    def test_repeated_compaction_and_late_old_slot_rows_stay_safe(self):
        attribution = {(ASSET, slot, "BUY"): Decimal("1.5")
                       for slot in range(100, 130)}
        with mock.patch.object(paper_simulator,
                               "MAX_SLOT_ATTRIBUTION_ROWS_PER_MINT",
                               SMALL_CAP):
            PaperSimulator._compact_slot_attribution(attribution)
            self.assertLessEqual(len(attribution), SMALL_CAP)
            # Late-evicted old-slot fills land beside the buckets, and
            # newer fills push the aggregate over the cap again.
            for slot in range(50, 58):
                attribution[(ASSET, slot, "SELL")] = Decimal("0.25")
            for slot in range(200, 220):
                attribution[(ASSET, slot,
                             "SELL" if slot % 2 else "BUY")] = Decimal("2")
            before = dict(attribution)
            PaperSimulator._compact_slot_attribution(attribution)
        self.assertLessEqual(len(attribution), SMALL_CAP)
        rows = [(slot, side, qty)
                for (_mint, slot, side), qty in attribution.items()]
        before_rows = [(slot, side, qty)
                       for (_mint, slot, side), qty in before.items()]
        for side in ("BUY", "SELL"):
            self.assertEqual(side_total(rows, side),
                             side_total(before_rows, side))
        for sell_slot in range(0, 300):
            self.assertLessEqual(prior_net(attribution, sell_slot),
                                 prior_net(before, sell_slot),
                                 f"sell_slot={sell_slot}")

    def test_zero_rows_dropped_and_under_cap_untouched(self):
        attribution = {(ASSET, 100, "BUY"): Decimal("0"),
                       (ASSET, 101, "BUY"): Decimal("5"),
                       (OTHER, 100, "SELL"): Decimal("0")}
        changed = PaperSimulator._compact_slot_attribution(attribution)
        self.assertEqual(changed, {ASSET, OTHER})
        self.assertEqual(attribution, {(ASSET, 101, "BUY"): Decimal("5")})
        changed = PaperSimulator._compact_slot_attribution(attribution)
        self.assertEqual(changed, set())


class CompactionThroughEvictionTests(unittest.TestCase):
    def test_growth_bounded_under_many_evicted_distinct_slots(self):
        with mock.patch.object(paper_simulator,
                               "MAX_SLOT_ATTRIBUTION_ROWS_PER_MINT",
                               SMALL_CAP):
            simulator = PaperSimulator(
                initial_balances={"USD": "100000"}, max_history_entries=2)
            # 40 BUYs at distinct slots; history keeps only the last 2
            # fills, so 38 distinct slots fold into the aggregate.
            for i, slot in enumerate(range(100, 140)):
                fill_buy(simulator, f"sig-buy-{slot}", slot,
                         quantity=str(Decimal("1.25") * (i + 1)))
            rows = simulator.slot_attribution(ASSET)
            self.assertLessEqual(len(rows), SMALL_CAP)
            evicted_total = sum(
                Fraction(Decimal("1.25") * (i + 1)) for i in range(38))
            self.assertEqual(side_total(rows, "BUY"), evicted_total)
            # A future SELL beyond every compacted slot is exact: its
            # eligible base is the whole balance.
            sell = copy_order(simulator, "sig-sell-1000", side="SELL",
                              slot=1000, fraction="1", quantity="1")
            outcomes = execute_pending_paper_orders(
                WALLET, simulator,
                price_provider=lambda mint: price(mint=mint))
            self.assertEqual(outcomes[0]["status"], "FILLED", outcomes)
            pinned = simulator.orders[sell["order_id"]]
            self.assertEqual(
                Decimal(pinned["details"]["eligible_quantity"]),
                sum((Decimal("1.25") * (i + 1) for i in range(40)),
                    Decimal("0")))
            self.assertEqual(simulator.balances[ASSET], Decimal("0"))

    def test_w7_scenario_still_pins_correctly_under_compaction(self):
        # W7: BUY slot 300 fills first and is evicted first; a slot-200
        # SELL must not sell the slot-300 tokens. Extra prior-slot BUYs
        # force compaction of the oldest attribution rows meanwhile.
        with mock.patch.object(paper_simulator,
                               "MAX_SLOT_ATTRIBUTION_ROWS_PER_MINT", 4):
            simulator = PaperSimulator(
                initial_balances={"USD": "100000"}, max_history_entries=2)
            fill_buy(simulator, "sig-buy-300", 300, quantity="10")
            fill_buy(simulator, "sig-buy-100", 100, quantity="10")
            for slot in range(101, 111):
                fill_buy(simulator, f"sig-buy-{slot}", slot, quantity="1")
            fill_buy(simulator, "sig-filler", 50, quantity="1", mint=OTHER)
            rows = simulator.slot_attribution(ASSET)
            self.assertLessEqual(len(rows), 4)
            # Balance 30 = slot300:10 + slot100:10 + slots101-110:10.
            self.assertEqual(simulator.balances[ASSET], Decimal("30"))
            sell = copy_order(simulator, "sig-sell-200", side="SELL",
                              slot=200, fraction="1", quantity="1")
            outcomes = execute_pending_paper_orders(
                WALLET, simulator,
                price_provider=lambda mint: price(mint=mint))
            self.assertEqual(outcomes[0]["status"], "FILLED", outcomes)
            pinned = simulator.orders[sell["order_id"]]
            # Only slots < 200 are eligible: 20, never the slot-300 10.
            self.assertEqual(
                Decimal(pinned["details"]["eligible_quantity"]),
                Decimal("20"))
            self.assertEqual(simulator.balances[ASSET], Decimal("10"))

    def test_compacted_attribution_survives_restart_and_bounds_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "paper.db"
            with mock.patch.object(paper_simulator,
                                   "MAX_SLOT_ATTRIBUTION_ROWS_PER_MINT",
                                   SMALL_CAP):
                simulator = PaperSimulator(
                    initial_balances={"USD": "100000"}, db_path=db_path,
                    max_history_entries=2)
                for slot in range(100, 140):
                    fill_buy(simulator, f"sig-buy-{slot}", slot,
                             quantity="1.5")
                rows_before = sorted(simulator.slot_attribution(ASSET))
                self.assertLessEqual(len(rows_before), SMALL_CAP)
                with sqlite3.connect(db_path) as db:
                    db_count = db.execute(
                        "SELECT COUNT(*) FROM simulator_slot_attribution "
                        "WHERE mint=?", (ASSET,)).fetchone()[0]
                self.assertLessEqual(db_count, SMALL_CAP)

                reopened = PaperSimulator(db_path=db_path,
                                          max_history_entries=2)
                self.assertEqual(sorted(reopened.slot_attribution(ASSET)),
                                 rows_before)
                self.assertEqual(
                    side_total(reopened.slot_attribution(ASSET), "BUY"),
                    Fraction(Decimal("1.5")) * 38)

    def test_legacy_unbounded_db_compacted_on_open(self):
        # A DB written before the bound existed: many attribution rows
        # inserted directly must compact (and persist) on open, with
        # totals conserved, without any schema change.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "paper.db"
            simulator = PaperSimulator(
                initial_balances={"USD": "10000", ASSET: "100"},
                db_path=db_path, max_history_entries=2)
            del simulator
            with sqlite3.connect(db_path) as db:
                with db:
                    db.executemany(
                        "INSERT INTO simulator_slot_attribution "
                        "VALUES(?,?,?,?)",
                        [(ASSET, slot, "BUY", "2.5")
                         for slot in range(100, 140)])
            with mock.patch.object(paper_simulator,
                                   "MAX_SLOT_ATTRIBUTION_ROWS_PER_MINT",
                                   SMALL_CAP):
                reopened = PaperSimulator(db_path=db_path,
                                          max_history_entries=2)
                rows = reopened.slot_attribution(ASSET)
                self.assertLessEqual(len(rows), SMALL_CAP)
                self.assertEqual(side_total(rows, "BUY"),
                                 Fraction(Decimal("2.5")) * 40)
                with sqlite3.connect(db_path) as db:
                    db_count = db.execute(
                        "SELECT COUNT(*) FROM simulator_slot_attribution "
                        "WHERE mint=?", (ASSET,)).fetchone()[0]
                self.assertLessEqual(db_count, SMALL_CAP)
                # Eligible base for a future sell is still exact:
                # opening (100 - 100 attributed) + all prior buys = 100.
                order = {"asset_mint": ASSET,
                         "details": {"source_slot": 1000}}
                self.assertEqual(
                    _eligible_sell_base(reopened, order, Decimal("100")),
                    Decimal("100"))
    def test_refresh_compacts_rows_written_by_older_instance(self):
        # Cross-instance: rows persisted beyond the cap by another
        # (older) instance are bounded in memory on refresh, totals
        # conserved; refresh is a read path and does not write, so the
        # DB converges on the next eviction store or reopen.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "paper.db"
            simulator = PaperSimulator(
                initial_balances={"USD": "10000"}, db_path=db_path,
                max_history_entries=2)
            with sqlite3.connect(db_path) as db:
                with db:
                    db.executemany(
                        "INSERT INTO simulator_slot_attribution "
                        "VALUES(?,?,?,?)",
                        [(ASSET, slot, "SELL" if slot % 3 == 0 else "BUY",
                          "1.25") for slot in range(100, 140)])
            with mock.patch.object(paper_simulator,
                                   "MAX_SLOT_ATTRIBUTION_ROWS_PER_MINT",
                                   SMALL_CAP):
                simulator._refresh_from_db()
                rows = simulator.slot_attribution(ASSET)
                self.assertLessEqual(len(rows), SMALL_CAP)
                self.assertEqual(
                    side_total(rows, "BUY") + side_total(rows, "SELL"),
                    Fraction(Decimal("1.25")) * 40)


if __name__ == "__main__":
    unittest.main()
