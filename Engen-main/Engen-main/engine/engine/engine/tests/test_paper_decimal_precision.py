"""D3: Decimal arithmetic beyond the default 28-significant-digit context.

Quantities/prices carrying more than 28 significant digits used to drift
under plain Decimal operators (which round to the ambient context):
buying then fully selling a 39-digit quantity left a non-zero residual
position and a rounded PnL. Exact-input paths (ledger, balances,
reservations, eligible-sell base, checkpoint fold, raw-amount scaling)
must now be exact at any operand size, ordinary magnitudes must keep
their historical string forms, and the global context must be untouched.
The one inherently inexact operation is division of a repeating
quotient; it is pinned below and reconciles exactly on full exit.
"""
import unittest
from datetime import datetime, timezone
from decimal import Decimal, getcontext
from fractions import Fraction

from engine.paper_copy_runner import _eligible_sell_base, _human_amount
from engine.paper_simulator import PaperSimulator
from engine.paper_trader import PaperTrader
from engine.pnl import (
    AverageCostLedger, MarketPrice, divide_decimal, realized_pnl_from_fills,
)

# 39 significant digits.
Q = "123456789012345678901234567890.123456789"
TINY = "0.000000000000000000000000000001"  # 1E-30
NOW = "2026-01-01T00:00:00+00:00"
MINT = "TokenMint1111111111111111111111111111111111"


def market_price(value):
    observed = datetime.now(timezone.utc).isoformat()
    return MarketPrice(
        MINT, Decimal(value), "USD", "test", observed,
        liquidity_usd=Decimal("20000"), liquidity_source="test",
        liquidity_observed_at=observed)


class LedgerPrecisionTests(unittest.TestCase):
    def test_buy_then_full_sell_huge_quantity_leaves_exactly_zero(self):
        ledger = AverageCostLedger()
        buy = ledger.buy(MINT, Q, "2")
        self.assertEqual(Fraction(buy["cash_cost"]), Fraction(Q) * 2)
        self.assertEqual(ledger.snapshot(MINT)["quantity"], Q)
        sell = ledger.sell(MINT, Q, "3")
        self.assertEqual(Fraction(sell["cash_proceeds"]), Fraction(Q) * 3)
        self.assertEqual(Fraction(sell["allocated_cost_basis"]),
                         Fraction(Q) * 2)
        self.assertEqual(Fraction(sell["realized_pnl"]), Fraction(Q))
        snapshot = ledger.snapshot(MINT)
        self.assertEqual(Decimal(snapshot["quantity"]), Decimal("0"))
        self.assertEqual(Decimal(snapshot["cost_basis"]), Decimal("0"))

    def test_huge_price_and_quantity_product_is_exact(self):
        price = "987654321098765432109876543210.5"  # 31 significant digits
        ledger = AverageCostLedger()
        buy = ledger.buy(MINT, Q, price, fee=TINY, network_fee=TINY)
        self.assertEqual(Fraction(buy["cash_cost"]),
                         Fraction(Q) * Fraction(price) + 2 * Fraction(TINY))
        sell = ledger.sell(MINT, Q, price)
        self.assertEqual(Fraction(sell["realized_pnl"]),
                         -2 * Fraction(TINY))

    def test_repeating_allocation_pinned_and_reconciles_on_full_exit(self):
        # Cost basis 10 over quantity 3: a partial allocation is the
        # repeating quotient 10/3, pinned at the historical 28 digits.
        ledger = AverageCostLedger()
        ledger.buy(MINT, "3", "3", fee="1")
        first = ledger.sell(MINT, "1", "4")
        self.assertEqual(first["allocated_cost_basis"],
                         "3.333333333333333333333333333")
        rest = ledger.sell(MINT, "2", "4")
        # Closing allocates the entire residual basis exactly, so total
        # realised PnL is exact despite the repeating intermediate.
        total = (Fraction(first["realized_pnl"])
                 + Fraction(rest["realized_pnl"]))
        self.assertEqual(total, Fraction(12 - 10))
        self.assertEqual(Decimal(ledger.snapshot(MINT)["quantity"]),
                         Decimal("0"))

    def test_full_withdrawal_huge_quantity_leaves_exactly_zero(self):
        ledger = AverageCostLedger()
        ledger.buy(MINT, Q, "2")
        ledger.withdrawal(MINT, Q)
        snapshot = ledger.snapshot(MINT)
        self.assertEqual(Decimal(snapshot["quantity"]), Decimal("0"))
        self.assertEqual(Decimal(snapshot["cost_basis"]), Decimal("0"))

    def test_realized_pnl_from_fills_huge_is_exact(self):
        fills = [
            {"side": "BUY", "asset_mint": MINT, "quantity": Q,
             "execution_price": "2", "fee": "0", "network_cost": "0",
             "created_at": NOW},
            {"side": "SELL", "asset_mint": MINT, "quantity": Q,
             "execution_price": "3", "fee": "0", "network_cost": "0",
             "created_at": NOW},
        ]
        result = realized_pnl_from_fills(fills)
        self.assertEqual(Fraction(result[MINT]["pnl"]), Fraction(Q))

    def test_ordinary_magnitudes_keep_historical_string_forms(self):
        ledger = AverageCostLedger()
        buy = ledger.buy(MINT, "10", "5")
        self.assertEqual(buy["cash_cost"], "50")
        sell = ledger.sell(MINT, "5", "10")
        self.assertEqual(sell["cash_proceeds"], "50")
        self.assertEqual(sell["allocated_cost_basis"], "25")
        self.assertEqual(sell["realized_pnl"], "25")
        snapshot = ledger.snapshot(MINT)
        self.assertEqual(snapshot["quantity"], "5")
        self.assertEqual(snapshot["cost_basis"], "25")

    def test_global_context_is_not_changed(self):
        before = getcontext().prec
        ledger = AverageCostLedger()
        ledger.buy(MINT, Q, "2")
        ledger.sell(MINT, Q, "3")
        self.assertEqual(getcontext().prec, before)

    def test_divide_decimal_repeating_quotient_is_pinned(self):
        # Division cannot be exact for repeating quotients; ordinary
        # operands keep 28 digits, huge operands keep their resolution.
        self.assertEqual(str(divide_decimal(Decimal("10"), Decimal("3"))),
                         "3.333333333333333333333333333")
        quotient = divide_decimal(Decimal(Q), Decimal("3"))
        self.assertGreater(len(quotient.as_tuple().digits), 28)
        self.assertEqual(Fraction(quotient), Fraction(Q) / 3)


class EligibleSellBasePrecisionTests(unittest.TestCase):
    def test_eligible_base_exact_at_huge_scale(self):
        class Simulator:
            orders = {
                "early": {"details": {"source_slot": 1}},
                "late": {"details": {"source_slot": 5}},
            }
            fills = [
                {"asset_mint": MINT, "order_id": "early", "side": "BUY",
                 "quantity": Q},
                {"asset_mint": MINT, "order_id": "late", "side": "BUY",
                 "quantity": TINY},
            ]

            def slot_attribution(self, mint):
                return []

        # Q + TINY exactly: TINY's 1 sits at the 30th decimal place.
        owned = Decimal("123456789012345678901234567890.123456789"
                        + "0" * 20 + "1")
        eligible = _eligible_sell_base(
            Simulator(),
            {"asset_mint": MINT, "details": {"source_slot": 3}},
            owned)
        # Only the early (prior-slot) buy is eligible, digit for digit;
        # plain Decimal sums rounded this to 28 significant digits.
        self.assertEqual(eligible, Decimal(Q))

    def test_eligible_base_exact_with_attribution_and_prior_sell(self):
        class Simulator:
            orders = {}
            fills = []

            def slot_attribution(self, mint):
                return [(1, "BUY", Decimal(Q)), (2, "SELL", Decimal(TINY)),
                        (9, "BUY", Decimal(TINY))]

        owned = Decimal(Q)  # Q - TINY + TINY, exactly
        eligible = _eligible_sell_base(
            Simulator(),
            {"asset_mint": MINT, "details": {"source_slot": 3}},
            owned)
        self.assertEqual(Fraction(eligible), Fraction(Q) - Fraction(TINY))


class SimulatorPrecisionTests(unittest.TestCase):
    def test_balances_and_checkpoint_fold_exact_at_huge_scale(self):
        simulator = PaperSimulator(
            {"USD": "1000000000000000000000000000000"},
            max_history_entries=1)
        buy = simulator.create_order("buy-huge", "BUY", MINT, Q, "USD",
                                     created_at=NOW)
        filled = simulator.execute_order(
            buy["order_id"], market_price("2"), now=NOW,
            slippage_bps=0, fee_bps=0)
        self.assertEqual(filled["status"], "FILLED")
        self.assertEqual(simulator.balances[MINT], Decimal(Q))
        self.assertEqual(
            Fraction(simulator.balances["USD"]),
            Fraction(10) ** 30 - Fraction(Q) * 2)

        sell = simulator.create_order("sell-huge", "SELL", MINT, Q, "USD",
                                      created_at=NOW)
        filled = simulator.execute_order(
            sell["order_id"], market_price("3"), now=NOW,
            slippage_bps=0, fee_bps=0)
        self.assertEqual(filled["status"], "FILLED")
        self.assertEqual(simulator.balances[MINT], Decimal("0"))
        # The buy fill was evicted into the PnL checkpoint (cap 1); the
        # retained sell replayed on the seeded checkpoint must still
        # realise exactly Q * (3 - 2).
        summary = simulator.pnl_summary()["realized_by_mint"][MINT]
        self.assertEqual(Fraction(summary["pnl"]), Fraction(Q))

        # One more fill evicts the sell itself into the checkpoint; the
        # folded realised PnL must remain exact.
        small = simulator.create_order("buy-small", "BUY", MINT, "1", "USD",
                                       created_at=NOW)
        simulator.execute_order(small["order_id"], market_price("2"),
                                now=NOW, slippage_bps=0, fee_bps=0)
        summary = simulator.pnl_summary()["realized_by_mint"][MINT]
        self.assertEqual(Fraction(summary["pnl"]), Fraction(Q))
        checkpoint = simulator._pnl_checkpoint[MINT]
        self.assertEqual(Fraction(checkpoint["realized_pnl"]), Fraction(Q))
        self.assertEqual(checkpoint["quantity"], Decimal("0"))

    def test_add_virtual_balance_and_reservation_exact(self):
        simulator = PaperSimulator({"USD": Q, MINT: Q})
        result = simulator.add_virtual_balance(MINT, TINY)
        self.assertEqual(
            Fraction(Decimal(result["balance"])),
            Fraction(Q) + Fraction(TINY))
        spec = PaperSimulator._reservation_for_order({
            "side": "SELL", "asset_mint": MINT, "quantity": "1",
            "details": {"pinned_base_quantity": Q,
                        "source_sell_fraction": "0.5"}})
        self.assertEqual(Fraction(spec[1]), Fraction(Q) / 2)

    def test_target_notional_huge_debit_matches_target_to_resolution(self):
        # Quantity is derived by division, so the debit is rounded back
        # to the target's 39-digit resolution (documented in
        # round_decimal_to_precision) instead of carrying dust beyond it.
        simulator = PaperSimulator(
            {"USD": "1000000000000000000000000000000"})
        order = simulator.create_order(
            "buy-target", "BUY", MINT, "1", "USD", created_at=NOW,
            details={"target_notional_usd": Q})
        result = simulator.execute_order(
            order["order_id"], market_price("4"), now=NOW)
        self.assertEqual(result["status"], "FILLED")
        net = Decimal(result["fill"]["net_quote"])
        self.assertLessEqual(abs(Fraction(net) - Fraction(Q)),
                             Fraction(1, 10 ** 8))
        self.assertEqual(
            Fraction(simulator.balances["USD"]),
            Fraction(10) ** 30 - Fraction(net))


class RawAmountScalingTests(unittest.TestCase):
    RAW = "123456789012345678901234567890123456789"  # 39 digits

    def test_human_amount_exact(self):
        amount = _human_amount({"delta_amount": self.RAW, "decimals": 9})
        self.assertEqual(amount, Decimal(Q))
        negative = _human_amount(
            {"delta_amount": "-" + self.RAW, "decimals": 9})
        self.assertEqual(Fraction(negative), -Fraction(Q))

    def test_trader_delta_exact(self):
        amount = PaperTrader._delta_for_mint(
            [{"mint": MINT, "delta_amount": self.RAW, "decimals": 9}], MINT)
        self.assertEqual(amount, Decimal(Q))

    def test_trader_balances_exact_at_huge_scale(self):
        trader = PaperTrader({"USDC": "1000000000000000000000000000000"})
        result = trader.process({
            "signature": "huge-buy",
            "available": True,
            "status": "success",
            "trade_signal": {"classification": "BUY_CANDIDATE",
                             "asset_mints": [MINT], "quote_mints": ["USDC"]},
            "token_balance_changes": [
                {"mint": MINT, "delta_amount": self.RAW, "decimals": 9},
                {"mint": "USDC", "delta_amount": "-1000000", "decimals": 6},
            ],
        })
        self.assertEqual(result["status"], "PAPER_FILLED")
        self.assertEqual(Decimal(trader.get_balances()[MINT]), Decimal(Q))
        self.assertEqual(
            Fraction(Decimal(trader.get_balances()["USDC"])),
            Fraction(10) ** 30 - 1)


if __name__ == "__main__":
    unittest.main()
