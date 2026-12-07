import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from engine.paper_copy_runner import (
    PRICE_CACHE_TTL_SECONDS,
    PriceSnapshotCache,
    queue_paper_orders,
    execute_pending_paper_orders,
)
from engine.paper_simulator import PaperSimulator
from engine.pnl import MarketPrice


WALLET = "11111111111111111111111111111111"
ASSET = "TokenMint1111111111111111111111111111111111"
ASSET2 = "TokenMint2222222222222222222222222222222222"
QUOTE = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


class FakeClock:
    """Mutable aware clock; callable, matching the runner's clock injection."""

    def __init__(self, start):
        self.current = start

    def __call__(self):
        return self.current

    def advance(self, seconds):
        self.current += timedelta(seconds=seconds)


def make_price(mint, observed_at, price="4"):
    return MarketPrice(
        mint=mint, price=Decimal(price), currency="USD",
        source="test-provider", observed_at=observed_at,
        liquidity_usd=Decimal("20000"), liquidity_source="test-provider",
        liquidity_observed_at=observed_at,
    )


class CountingProvider:
    """Fake price provider that records every call (the cache's proof)."""

    def __init__(self, clock=None, price="4"):
        self.calls = []
        self.clock = clock
        self.price = price

    def __call__(self, mint):
        self.calls.append(mint)
        moment = self.clock() if self.clock else datetime.now(timezone.utc)
        return make_price(mint, moment.isoformat(), self.price)


def direct_order(simulator, signal_id, *, side="BUY", mint=ASSET, slot=100,
                 created_at="2026-01-01T00:00:00+00:00", sell_fraction=None):
    details = {
        "origin": "AUTOMATIC_WALLET_COPY",
        "source_wallet": WALLET,
        "source_slot": slot,
        "source_block_time": 1700000000 + (slot or 0),
    }
    if sell_fraction is not None:
        details["source_sell_fraction"] = sell_fraction
    return simulator.create_order(
        signal_id=signal_id, side=side, asset_mint=mint, quantity="1",
        quote_mint="USD", created_at=created_at, details=details,
    )


class FakeSimulator:
    def __init__(self):
        self.orders = {}
        self.balances = {"USD": Decimal("1000"), ASSET: Decimal("10")}

    def create_order(self, signal_id, side, asset_mint, quantity, quote_mint, *, created_at, details=None):
        if signal_id in self.orders:
            return {"status": "DUPLICATE", "signal_id": signal_id}
        order = {
            "order_id": "paper-order-1",
            "signal_id": signal_id,
            "side": side,
            "asset_mint": asset_mint,
            "quantity": quantity,
            "quote_mint": quote_mint,
            "status": "CREATED",
            "details": details or {},
        }
        self.orders[signal_id] = order
        return order


def candidate_result(*, confirmation="finalized", classification="BUY_CANDIDATE"):
    asset_delta = "2500000" if classification == "BUY_CANDIDATE" else "-2500000"
    quote_delta = "-10000000" if classification == "BUY_CANDIDATE" else "10000000"
    asset_pre = "0" if classification == "BUY_CANDIDATE" else "10000000"
    asset_post = "2500000" if classification == "BUY_CANDIDATE" else "7500000"
    return {
        "signature": "sig-test-1",
        "status": "success",
        "metadata_complete": True,
        "signers": [WALLET],
        "signature_observation": {
            "confirmation_status": confirmation,
            "slot": 123,
            "block_time": 1700000000,
        },
        "trade_signal": {
            "classification": classification,
            "asset_mints": [ASSET],
            "quote_mints": [QUOTE],
        },
        "token_balance_changes": [
            {
                "owner": WALLET, "mint": ASSET, "decimals": 6,
                "delta_amount": asset_delta,
                "pre_amount": asset_pre,
                "post_amount": asset_post,
            },
            {
                "owner": WALLET, "mint": QUOTE, "decimals": 6,
                "delta_amount": quote_delta,
            },
        ],
    }


class PaperCopyRunnerTests(unittest.TestCase):
    def test_aggregates_multiple_token_accounts_for_same_asset_and_quote(self):
        result = candidate_result()
        asset, quote = result["token_balance_changes"]
        result["token_balance_changes"] = [
            {**asset, "delta_amount": "1000000", "pre_amount": "0", "post_amount": "1000000"},
            {**asset, "delta_amount": "1500000", "pre_amount": "0", "post_amount": "1500000"},
            {**quote, "delta_amount": "-4000000"},
            {**quote, "delta_amount": "-6000000"},
        ]
        simulator = FakeSimulator()
        queued = queue_paper_orders(WALLET, [result], simulator)
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["side"], "BUY")
        self.assertEqual(queued[0]["target_notional_usd"], "10")

    def test_confirmed_candidate_creates_deduplicated_paper_order(self):
        simulator = FakeSimulator()
        queued = queue_paper_orders(WALLET, [candidate_result()], simulator)

        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["side"], "BUY")
        self.assertEqual(queued[0]["quantity"], "1")
        self.assertEqual(queued[0]["target_notional_usd"], "10")
        self.assertEqual(queued[0]["sizing_mode"], "SOURCE_PERCENT")
        self.assertEqual(queued[0]["sizing_value"], "5")
        self.assertEqual(queued[0]["source_quote_mint"], QUOTE)
        self.assertEqual(queued[0]["execution_state"], "AWAITING_VERIFIED_MARKET_DATA")
        self.assertEqual(len(simulator.orders), 1)
        duplicate = queue_paper_orders(WALLET, [candidate_result()], simulator)
        self.assertEqual(duplicate, [])
        order = next(iter(simulator.orders.values()))
        self.assertEqual(order["details"]["origin"], "AUTOMATIC_WALLET_COPY")
        self.assertEqual(order["details"]["source_quote_mint"], QUOTE)
        self.assertEqual(order["quote_mint"], "USD")
        self.assertFalse(order["details"]["real_trading"])
        self.assertFalse(order["details"]["transaction_broadcast"])

    def test_source_percentage_scales_source_token_quantity(self):
        simulator = FakeSimulator()
        queued = queue_paper_orders(
            WALLET, [candidate_result()], simulator,
            copy_settings={"sizing_mode": "SOURCE_PERCENT", "sizing_value": 20, "max_buy_usd": 1000},
        )
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["quantity"], "1")
        self.assertEqual(queued[0]["target_notional_usd"], "200")
        self.assertEqual(queued[0]["sizing_mode"], "SOURCE_PERCENT")

    def test_fixed_usd_size_is_recorded_for_verified_price_conversion(self):
        simulator = FakeSimulator()
        queued = queue_paper_orders(
            WALLET, [candidate_result()], simulator,
            copy_settings={"sizing_mode": "FIXED_USD", "sizing_value": "25", "max_buy_usd": 1000},
        )
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["sizing_mode"], "FIXED_USD")
        self.assertEqual(queued[0]["target_notional_usd"], "25")
        order = next(iter(simulator.orders.values()))
        self.assertEqual(order["details"]["target_notional_usd"], "25")

    def test_invalid_sizing_settings_are_rejected(self):
        with self.assertRaises(ValueError):
            queue_paper_orders(
                WALLET, [candidate_result()], FakeSimulator(),
                copy_settings={"sizing_mode": "SOURCE_PERCENT", "sizing_value": 101},
            )
        with self.assertRaises(ValueError):
            queue_paper_orders(
                WALLET, [candidate_result()], FakeSimulator(),
                copy_settings={"sizing_mode": "UNSUPPORTED", "sizing_value": 10},
            )

    def test_unconfirmed_or_unknown_transaction_is_not_copied(self):
        simulator = FakeSimulator()
        unconfirmed = candidate_result(confirmation="processed")
        unknown = candidate_result(classification="UNKNOWN")
        queued = queue_paper_orders(WALLET, [unconfirmed, unknown], simulator)

        self.assertEqual(queued, [])
        self.assertEqual(simulator.orders, {})

    def test_sell_candidate_maps_to_sell_order(self):
        simulator = FakeSimulator()
        queued = queue_paper_orders(
            WALLET, [candidate_result(classification="SELL_CANDIDATE")], simulator
        )
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["side"], "SELL")

    def test_global_maximum_caps_fixed_and_percentage_buys(self):
        simulator = FakeSimulator()
        queued = queue_paper_orders(
            WALLET, [candidate_result()], simulator,
            copy_settings={"sizing_mode": "SOURCE_PERCENT", "sizing_value": 20, "max_buy_usd": 10},
        )
        self.assertEqual(queued[0]["target_notional_usd"], "10")
        self.assertEqual(queued[0]["sizing_mode"], "SOURCE_PERCENT")

    def test_mirror_amount_uses_stable_quote_notional(self):
        simulator = FakeSimulator()
        queued = queue_paper_orders(
            WALLET, [candidate_result()], simulator,
            copy_settings={"sizing_mode": "MIRROR_AMOUNT", "sizing_value": 10},
        )
        self.assertEqual(queued[0]["target_notional_usd"], "10")

    def test_sell_uses_source_position_fraction_not_buy_sizing(self):
        simulator = FakeSimulator()
        simulator.balances[ASSET] = Decimal("10")
        queued = queue_paper_orders(
            WALLET, [candidate_result(classification="SELL_CANDIDATE")], simulator,
            copy_settings={"sizing_mode": "FIXED_USD", "sizing_value": 100, "max_buy_usd": 5},
        )
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["side"], "SELL")
        self.assertEqual(Decimal(queued[0]["quantity"]), Decimal("1"))
        order = next(iter(simulator.orders.values()))
        self.assertEqual(Decimal(order["details"]["source_sell_fraction"]), Decimal("0.25"))
        self.assertEqual(queued[0]["sizing_mode"], "SOURCE_POSITION_REDUCTION")
        self.assertIsNone(queued[0]["target_notional_usd"])

    def test_sell_execution_uses_fraction_of_current_paper_position(self):
        simulator = PaperSimulator(initial_balances={"USD": "1000", ASSET: "10"})
        queued = queue_paper_orders(
            WALLET, [candidate_result(classification="SELL_CANDIDATE")], simulator,
            copy_settings={"sizing_mode": "FIXED_USD", "sizing_value": 100, "max_buy_usd": 5},
        )
        self.assertEqual(len(queued), 1)
        observed_at = datetime.now(timezone.utc).isoformat()

        def provider(mint):
            return MarketPrice(
                mint=mint, price=Decimal("4"), currency="USD",
                source="test-provider", observed_at=observed_at,
                liquidity_usd=Decimal("20000"), liquidity_source="test-provider",
                liquidity_observed_at=observed_at,
            )

        outcomes = execute_pending_paper_orders(WALLET, simulator, provider)
        self.assertEqual(outcomes[0]["status"], "FILLED")
        self.assertEqual(Decimal(simulator.report()["fills"][0]["quantity"]), Decimal("2.5"))
        self.assertEqual(Decimal(simulator.report()["balances"][ASSET]), Decimal("7.5"))
        self.assertFalse(simulator.report()["real_trading"])
        self.assertFalse(simulator.report()["transaction_broadcast"])

    def test_sell_without_known_source_pre_balance_is_skipped(self):
        simulator = FakeSimulator()
        result = candidate_result(classification="SELL_CANDIDATE")
        result["token_balance_changes"][0].pop("pre_amount")
        queued = queue_paper_orders(WALLET, [result], simulator)
        self.assertEqual(queued, [])

    def test_buy_only_mode_does_not_queue_sell_orders(self):
        simulator = FakeSimulator()
        queued = queue_paper_orders(
            WALLET,
            [candidate_result(classification="SELL_CANDIDATE")],
            simulator,
            allowed_sides="BUY",
        )
        self.assertEqual(queued, [])
        self.assertEqual(simulator.orders, {})

    def test_sell_only_mode_does_not_queue_buy_orders(self):
        simulator = FakeSimulator()
        queued = queue_paper_orders(
            WALLET,
            [candidate_result(classification="BUY_CANDIDATE")],
            simulator,
            allowed_sides="SELL",
        )
        self.assertEqual(queued, [])
        self.assertEqual(simulator.orders, {})

    def test_both_mode_allows_buy_and_sell_orders(self):
        buy_simulator = FakeSimulator()
        sell_simulator = FakeSimulator()
        buy = queue_paper_orders(
            WALLET, [candidate_result(classification="BUY_CANDIDATE")],
            buy_simulator, allowed_sides="BOTH",
        )
        sell = queue_paper_orders(
            WALLET, [candidate_result(classification="SELL_CANDIDATE")],
            sell_simulator, allowed_sides="BOTH",
        )
        self.assertEqual([item["side"] for item in buy], ["BUY"])
        self.assertEqual([item["side"] for item in sell], ["SELL"])

    def test_invalid_copy_direction_is_rejected(self):
        with self.assertRaises(ValueError):
            queue_paper_orders(WALLET, [], FakeSimulator(), allowed_sides="SOMETHING")

    def test_pending_copy_order_fills_only_with_fresh_liquid_market_data(self):
        simulator = PaperSimulator()
        simulator.add_virtual_balance("USD", "1000")
        queued = queue_paper_orders(WALLET, [candidate_result()], simulator)
        self.assertEqual(len(queued), 1)

        observed_at = datetime.now(timezone.utc).isoformat()

        def provider(mint):
            self.assertEqual(mint, ASSET)
            return MarketPrice(
                mint=mint,
                price=Decimal("4"),
                currency="USD",
                source="test-provider",
                observed_at=observed_at,
                liquidity_usd=Decimal("20000"),
                liquidity_source="test-provider",
                liquidity_observed_at=observed_at,
            )

        outcomes = execute_pending_paper_orders(WALLET, simulator, provider)
        self.assertEqual(outcomes[0]["status"], "FILLED")
        report = simulator.report()
        self.assertEqual(report["orders"][0]["status"], "FILLED")
        # E2 all-in sizing: quantity = target / (execution x (1 + fee)), so a
        # $10 target BUY at $4 (50bps slippage, 10bps fee) fills 2.4850...
        # units and debits exactly $10, not 2.5 units / ~$10.06 as before.
        expected_qty = Decimal("10") / (Decimal("4") * Decimal("1.005") * Decimal("1.001"))
        self.assertEqual(Decimal(report["balances"][ASSET]), expected_qty)
        self.assertLessEqual(abs(Decimal(report["balances"]["USD"]) - Decimal("990")),
                             Decimal("1e-20"))
        self.assertFalse(report["real_trading"])
        self.assertFalse(report["transaction_broadcast"])

    def test_fixed_usd_paper_order_uses_fresh_price_to_calculate_quantity(self):
        simulator = PaperSimulator()
        simulator.add_virtual_balance("USD", "1000")
        queued = queue_paper_orders(
            WALLET, [candidate_result()], simulator,
            copy_settings={"sizing_mode": "FIXED_USD", "sizing_value": "25", "max_buy_usd": 1000},
        )
        self.assertEqual(len(queued), 1)
        observed_at = datetime.now(timezone.utc).isoformat()

        def provider(mint):
            return MarketPrice(
                mint=mint, price=Decimal("4"), currency="USD",
                source="test-provider", observed_at=observed_at,
                liquidity_usd=Decimal("20000"), liquidity_source="test-provider",
                liquidity_observed_at=observed_at,
            )

        outcomes = execute_pending_paper_orders(WALLET, simulator, provider)
        self.assertEqual(outcomes[0]["status"], "FILLED")
        report = simulator.report()
        # E2 all-in sizing: quantity = target / (execution x (1 + fee)), so a
        # $25 target BUY at $4 (50bps slippage, 10bps fee) fills 6.2126...
        # units and debits exactly $25, not 6.25 units / ~$25.15 as before.
        expected_qty = Decimal("25") / (Decimal("4") * Decimal("1.005") * Decimal("1.001"))
        self.assertEqual(Decimal(report["orders"][0]["quantity"]), expected_qty)
        self.assertEqual(Decimal(report["balances"][ASSET]), expected_qty)
        self.assertLessEqual(abs(Decimal(report["balances"]["USD"]) - Decimal("975")),
                             Decimal("1e-20"))
        self.assertFalse(report["real_trading"])
        self.assertFalse(report["transaction_broadcast"])

    def test_missing_market_data_leaves_copy_order_queued(self):
        simulator = PaperSimulator()
        simulator.add_virtual_balance("USD", "1000")
        queue_paper_orders(WALLET, [candidate_result()], simulator)
        outcomes = execute_pending_paper_orders(
            WALLET, simulator, price_provider=lambda mint: None
        )
        self.assertEqual(outcomes[0]["status"], "WAITING_FOR_MARKET_DATA")
        self.assertEqual(simulator.report()["orders"][0]["status"], "CREATED")

    def test_unknown_quote_mint_can_use_fixed_virtual_sizing_but_not_mirror_usd(self):
        result = candidate_result()
        unknown_quote = "UnknownQuoteMint111111111111111111111111"
        result["trade_signal"]["quote_mints"] = [unknown_quote]
        result["token_balance_changes"][1]["mint"] = unknown_quote

        simulator = FakeSimulator()
        queued = queue_paper_orders(
            WALLET, [result], simulator,
            copy_settings={"sizing_mode": "SOURCE_PERCENT", "sizing_value": 5, "max_buy_usd": 10},
        )
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["target_notional_usd"], "10")

        mirror_simulator = FakeSimulator()
        mirrored = queue_paper_orders(
            WALLET, [result], mirror_simulator,
            copy_settings={"sizing_mode": "MIRROR_AMOUNT", "sizing_value": 10, "max_buy_usd": 10},
        )
        self.assertEqual(mirrored, [])
        self.assertEqual(mirror_simulator.orders, {})


class PriceCacheAndOrderingTests(unittest.TestCase):
    def test_same_mint_pending_orders_share_one_provider_call(self):
        simulator = PaperSimulator(initial_balances={"USD": "1000"})
        for idx in range(3):
            direct_order(simulator, f"sig-buy-{idx}", slot=100 + idx)
        provider = CountingProvider()
        outcomes = execute_pending_paper_orders(WALLET, simulator, provider)
        self.assertEqual(provider.calls, [ASSET])
        self.assertEqual([item["status"] for item in outcomes], ["FILLED"] * 3)
        fills = simulator.report()["fills"]
        self.assertEqual(len(fills), 3)
        self.assertEqual({fill["reference_price"] for fill in fills}, {"4"})

    def test_different_mints_use_separate_cache_entries(self):
        simulator = PaperSimulator(initial_balances={"USD": "1000"})
        direct_order(simulator, "sig-mint-1", mint=ASSET, slot=100)
        direct_order(simulator, "sig-mint-2", mint=ASSET2, slot=101)
        provider = CountingProvider()
        outcomes = execute_pending_paper_orders(WALLET, simulator, provider)
        self.assertEqual(sorted(provider.calls), sorted([ASSET, ASSET2]))
        self.assertEqual([item["status"] for item in outcomes], ["FILLED"] * 2)

    def test_ttl_expiry_refetches_on_later_run(self):
        self.assertEqual(PRICE_CACHE_TTL_SECONDS, 2.0)
        clock = FakeClock(datetime(2026, 1, 1, tzinfo=timezone.utc))
        cache = PriceSnapshotCache(ttl_seconds=2.0, clock=clock)
        provider = CountingProvider(clock=clock)
        simulator = PaperSimulator(initial_balances={"USD": "1000"})

        direct_order(simulator, "sig-ttl-1", slot=100)
        outcomes = execute_pending_paper_orders(
            WALLET, simulator, provider, price_cache=cache
        )
        self.assertEqual(outcomes[0]["status"], "FILLED")
        self.assertEqual(len(provider.calls), 1)

        clock.advance(1)  # within TTL: second run reuses the snapshot
        direct_order(simulator, "sig-ttl-2", slot=101)
        outcomes = execute_pending_paper_orders(
            WALLET, simulator, provider, price_cache=cache
        )
        self.assertEqual(outcomes[0]["status"], "FILLED")
        self.assertEqual(len(provider.calls), 1)

        clock.advance(3)  # cache age 4 s > 2 s TTL: second fetch happens
        direct_order(simulator, "sig-ttl-3", slot=102)
        outcomes = execute_pending_paper_orders(
            WALLET, simulator, provider, price_cache=cache
        )
        self.assertEqual(outcomes[0]["status"], "FILLED")
        self.assertEqual(len(provider.calls), 2)

    def test_failed_fetch_is_not_cached(self):
        for failure in ("raise", "none"):
            with self.subTest(failure=failure):
                simulator = PaperSimulator(initial_balances={"USD": "1000"})
                direct_order(simulator, f"sig-fail-{failure}", slot=100)
                calls = []

                def flaky_provider(mint):
                    calls.append(mint)
                    if len(calls) == 1:
                        if failure == "raise":
                            raise RuntimeError("provider down")
                        return None
                    return make_price(
                        mint, datetime.now(timezone.utc).isoformat()
                    )

                outcomes = execute_pending_paper_orders(
                    WALLET, simulator, flaky_provider
                )
                self.assertEqual(outcomes[0]["status"], "WAITING_FOR_MARKET_DATA")
                self.assertEqual(
                    simulator.report()["orders"][0]["status"], "CREATED"
                )
                outcomes = execute_pending_paper_orders(
                    WALLET, simulator, flaky_provider
                )
                self.assertEqual(outcomes[0]["status"], "FILLED")
                self.assertEqual(len(calls), 2)

    def test_stale_cached_price_is_refetched_not_used(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        clock = FakeClock(start)
        # TTL is deliberately huge so only the freshness check can save us.
        cache = PriceSnapshotCache(ttl_seconds=300, clock=clock)
        stale = make_price(ASSET, (start - timedelta(seconds=59)).isoformat())
        cache.put(ASSET, stale)  # fresh (59 s) at put time, so it is stored
        clock.advance(2)  # now 61 s old: stale per execute_order's 60 s limit

        simulator = PaperSimulator(initial_balances={"USD": "1000"})
        direct_order(simulator, "sig-stale", slot=100)
        provider = CountingProvider(clock=clock, price="5")
        outcomes = execute_pending_paper_orders(
            WALLET, simulator, provider, price_cache=cache
        )
        self.assertEqual(provider.calls, [ASSET])
        self.assertEqual(outcomes[0]["status"], "FILLED")
        fill = simulator.report()["fills"][0]
        self.assertEqual(fill["reference_price"], "5")

    def _queue_out_of_order_sells(self, simulator):
        # Both sells were queued in the SAME scan (identical created_at) but
        # inserted out of source order: the 100% sell (slot 200) first, the
        # 50% sell (slot 100) second. The slot refinement of the sort key
        # must still execute the 50% sell before the 100% sell.
        # (Setup changed in the R7 follow-up: the original used distinct,
        # slot-anticorrelated created_at values, which encoded the old
        # slot-primary semantics. Under the queue-time-primary key, distinct
        # created_at values mean "queued at different times" and queue time
        # legitimately wins; a same-scan batch shares one created_at.)
        sell_all = direct_order(
            simulator, "sig-sell-all", side="SELL", slot=200,
            created_at="2026-01-01T00:00:01+00:00", sell_fraction="1",
        )
        sell_half = direct_order(
            simulator, "sig-sell-half", side="SELL", slot=100,
            created_at="2026-01-01T00:00:01+00:00", sell_fraction="0.5",
        )
        return sell_half, sell_all

    def _assert_slot_ordered_sells(self, simulator, sell_half, sell_all):
        provider = CountingProvider()
        outcomes = execute_pending_paper_orders(WALLET, simulator, provider)
        self.assertEqual(
            [item["order_id"] for item in outcomes],
            [sell_half["order_id"], sell_all["order_id"]],
        )
        self.assertEqual([item["status"] for item in outcomes], ["FILLED"] * 2)
        report = simulator.report()
        # 50% of 10 = 5, then 100% of the remaining 5 = 5: quantities conserve.
        self.assertEqual(
            [Decimal(fill["quantity"]) for fill in report["fills"]],
            [Decimal("5"), Decimal("5")],
        )
        self.assertEqual(Decimal(report["balances"][ASSET]), Decimal("0"))
        # Each sell nets 5 * 3.98 - 0.0199 fee = 19.8801 USD at price 4.
        self.assertEqual(Decimal(report["balances"]["USD"]), Decimal("39.7602"))

    def test_sells_execute_in_source_slot_order_not_insertion_order(self):
        simulator = PaperSimulator(initial_balances={"USD": "0", ASSET: "10"})
        sell_half, sell_all = self._queue_out_of_order_sells(simulator)
        self._assert_slot_ordered_sells(simulator, sell_half, sell_all)

    def test_sells_execute_in_source_slot_order_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "paper.db"
            simulator = PaperSimulator(
                initial_balances={"USD": "0", ASSET: "10"}, db_path=db_path
            )
            sell_half, sell_all = self._queue_out_of_order_sells(simulator)

            reopened = PaperSimulator(db_path=db_path)
            # Reload (now ORDER BY rowid) still yields insertion order, i.e.
            # the 100% sell first; the runner's slot sort must correct it.
            self.assertEqual(
                [order["signal_id"] for order in reopened.orders.values()],
                ["sig-sell-all", "sig-sell-half"],
            )
            self._assert_slot_ordered_sells(reopened, sell_half, sell_all)

    def test_earlier_unslotted_buy_executes_before_later_slotted_sell(self):
        # R7 Defect 1: an unslotted BUY queued EARLIER than a slotted SELL
        # must execute first (queue time is primary), so the SELL fills in
        # the same scan against the post-BUY position instead of waiting a
        # full scan (or, with a pre-existing position, selling the wrong base).
        simulator = PaperSimulator(initial_balances={"USD": "1000"})
        buy = simulator.create_order(
            signal_id="sig-unslotted-buy", side="BUY", asset_mint=ASSET,
            quantity="1", quote_mint="USD",
            created_at="2026-01-01T00:00:01+00:00",
            details={"origin": "AUTOMATIC_WALLET_COPY", "source_wallet": WALLET},
        )
        sell = simulator.create_order(
            signal_id="sig-slotted-sell", side="SELL", asset_mint=ASSET,
            quantity="1", quote_mint="USD",
            created_at="2026-01-01T00:00:02+00:00",
            details={
                "origin": "AUTOMATIC_WALLET_COPY",
                "source_wallet": WALLET,
                "source_slot": 1,
                "source_block_time": 1700000001,
                "source_sell_fraction": "0.5",
            },
        )
        provider = CountingProvider()
        outcomes = execute_pending_paper_orders(WALLET, simulator, provider)
        self.assertEqual(
            [item["order_id"] for item in outcomes],
            [buy["order_id"], sell["order_id"]],
        )
        self.assertEqual([item["status"] for item in outcomes], ["FILLED"] * 2)
        report = simulator.report()
        # BUY fills 1 token; SELL then sells exactly 50% of that new position.
        self.assertEqual(
            [Decimal(fill["quantity"]) for fill in report["fills"]],
            [Decimal("1"), Decimal("0.5")],
        )
        self.assertEqual(Decimal(report["balances"][ASSET]), Decimal("0.5"))

    def test_provider_mismatch_refetches_within_ttl(self):
        # R7 Defect 3a: a cached snapshot is bound to the provider that
        # produced it; a run with a different provider must call it, not
        # silently serve the first provider's price.
        simulator = PaperSimulator(initial_balances={"USD": "1000"})
        direct_order(simulator, "sig-provider-1", slot=100)
        provider_one = CountingProvider(price="4")
        outcomes = execute_pending_paper_orders(WALLET, simulator, provider_one)
        self.assertEqual(outcomes[0]["status"], "FILLED")
        self.assertEqual(provider_one.calls, [ASSET])

        direct_order(simulator, "sig-provider-2", slot=101)
        provider_two = CountingProvider(price="5")
        outcomes = execute_pending_paper_orders(WALLET, simulator, provider_two)
        self.assertEqual(provider_two.calls, [ASSET])
        self.assertEqual(outcomes[0]["status"], "FILLED")
        fill = simulator.report()["fills"][-1]
        self.assertEqual(fill["reference_price"], "5")

    def test_low_liquidity_snapshot_is_not_reused(self):
        # R7 Defect 3b: a snapshot below the execution minimum liquidity can
        # never fill, so it must not be served from cache for the whole TTL;
        # the next run refetches and can fill once a liquid pool appears.
        simulator = PaperSimulator(initial_balances={"USD": "1000"})
        direct_order(simulator, "sig-low-liquidity", slot=100)
        calls = []

        def improving_provider(mint):
            calls.append(mint)
            moment = datetime.now(timezone.utc).isoformat()
            if len(calls) == 1:
                return MarketPrice(
                    mint=mint, price=Decimal("4"), currency="USD",
                    source="test-provider", observed_at=moment,
                    liquidity_usd=Decimal("5000"),
                    liquidity_source="test-provider",
                    liquidity_observed_at=moment,
                )
            return make_price(mint, moment)

        outcomes = execute_pending_paper_orders(
            WALLET, simulator, improving_provider
        )
        self.assertEqual(outcomes[0]["status"], "WAITING_FOR_MARKET_DATA")
        self.assertEqual(len(calls), 1)

        outcomes = execute_pending_paper_orders(
            WALLET, simulator, improving_provider
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(outcomes[0]["status"], "FILLED")


if __name__ == "__main__":
    unittest.main()
