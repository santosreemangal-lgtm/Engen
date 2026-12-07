"""Conservative average-cost P&L accounting for simulation and reporting.

All monetary values use Decimal. Prices must be sourced and timestamped. Unknown
basis or stale/missing prices produce unavailable P&L, never a fabricated zero.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext


PORTFOLIO_CURRENCY = "USD"
COST_BASIS_METHOD = "average_cost"

# --- Exact Decimal arithmetic beyond the default 28-digit context (D3) ---
# Plain ``+``/``-``/``*`` (and even unary ``-``/``abs``) round to the
# ambient context precision (28 significant digits by default), so a
# quantity/price carrying more digits silently drifted: e.g. buying then
# fully selling 123456789012345678901234567890.123456789 left a residual
# position instead of exactly zero. The helpers below run each operation
# in a *local* context whose precision is computed from the operands, so
# addition/subtraction/multiplication are exact for operands of any
# realistic size (precision capped at _MAX_EXACT_PRECISION significant
# digits, far beyond token/price magnitudes, so a crafted extreme
# exponent such as 1E+1000000 cannot force unbounded digit growth),
# while results for ordinary magnitudes (<= 28 significant digits) are
# bit-for-bit the plain-operation results, string form included. The
# global context is never touched.
#
# Division is different: a quotient such as 10/3 has no finite Decimal
# form, so no precision makes it exact. ``divide_decimal`` therefore
# rounds at max(28, operand significant digits), capped at
# _MAX_DIVISION_PRECISION so repeated divisions cannot grow digit counts
# without bound; callers that carry the residual (average-cost allocation
# keeps ``cost_basis - allocated``) still reconcile exactly when the
# position fully closes, because closing allocates the entire remaining
# basis. Quotients that always terminate (division by a power of ten)
# use ``exact_decimal_divide_by_power_of_ten`` and stay exact at any size.
_BASE_PRECISION = 28
_MAX_DIVISION_PRECISION = 1000
_MAX_EXACT_PRECISION = 1000


def _significant_digits(value):
    return len(value.as_tuple().digits)


def _sum_precision(values):
    """Precision that makes adding/subtracting ``values`` exact."""
    highest = None
    lowest = None
    for value in values:
        exponent = value.as_tuple().exponent
        # adjusted() is the exponent of the most significant digit; for
        # zero it is the stored exponent, which is what we want here.
        top = value.adjusted()
        highest = top if highest is None else max(highest, top)
        lowest = exponent if lowest is None else min(lowest, exponent)
    if highest is None:
        return _BASE_PRECISION
    # Span of digit places covered, plus room for carries when many
    # values are summed.
    return min(_MAX_EXACT_PRECISION,
               max(_BASE_PRECISION,
                   highest - lowest + 2 + len(str(len(values)))))


def exact_decimal_sum(values):
    """Sum Decimals exactly, beyond the default 28-digit context."""
    values = list(values)
    if not values:
        return Decimal("0")
    with localcontext() as context:
        context.prec = _sum_precision(values)
        return sum(values, Decimal("0"))


def exact_decimal_add(left, right):
    with localcontext() as context:
        context.prec = _sum_precision((left, right))
        return left + right


def exact_decimal_subtract(left, right):
    with localcontext() as context:
        context.prec = _sum_precision((left, right))
        return left - right


def exact_decimal_multiply(left, right):
    with localcontext() as context:
        context.prec = min(
            _MAX_EXACT_PRECISION,
            max(_BASE_PRECISION,
                _significant_digits(left) + _significant_digits(right)))
        return left * right


def exact_decimal_negate(value):
    """``-value`` without context rounding (unary minus rounds >28 digits).

    Zero keeps the plain-operation form (positive zero, same exponent)
    rather than copy_negate's negative zero.
    """
    if value == 0:
        return value.copy_abs()
    return value.copy_negate()


def exact_decimal_abs(value):
    """``abs(value)`` without context rounding."""
    return value.copy_abs()


def divide_decimal(numerator, denominator, *, min_precision=None):
    """Divide, preserving operand resolution beyond 28 significant digits.

    Exact when the quotient terminates within the computed precision;
    otherwise rounded there (see the D3 note above). Ordinary operands
    keep the historical 28-digit result exactly.
    """
    precision = max(_BASE_PRECISION, _significant_digits(numerator),
                    _significant_digits(denominator), min_precision or 0)
    with localcontext() as context:
        context.prec = min(precision, _MAX_DIVISION_PRECISION)
        return numerator / denominator


def round_decimal_to_precision(value, precision):
    """Round ``value`` to ``precision`` significant digits (at least 28).

    For amounts derived from a rounded quotient (e.g. a quantity sized
    from a target notional): the exact product of that quotient carries
    spurious digits beyond the quotient's resolution, and rounding the
    monetary result back to that resolution is what keeps the debit
    equal to the target instead of target +/- 1e-26 dust.
    """
    with localcontext() as context:
        context.prec = max(_BASE_PRECISION, precision)
        return +value


def exact_decimal_divide_by_power_of_ten(value, exponent):
    """``value / 10**exponent`` exactly at any operand size.

    The quotient always terminates with the numerator's digits, so a
    precision of max(28, numerator digits) is exact and reproduces the
    plain-division string form for ordinary magnitudes.
    """
    with localcontext() as context:
        context.prec = max(_BASE_PRECISION, _significant_digits(value))
        return value / (Decimal(10) ** exponent)


def decimal_value(value, field, *, allow_zero=False):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"{field} must be a valid decimal.") from exc
    if not number.is_finite() or number < 0 or (not allow_zero and number == 0):
        raise ValueError(f"{field} must be finite and {'non-negative' if allow_zero else 'positive'}.")
    return number


def parse_timestamp(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Timestamp must be a timezone-aware ISO-8601 string.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Timestamp must be ISO-8601.") from exc
    if parsed.tzinfo is None:
        raise ValueError("Timestamp must include a timezone.")
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class MarketPrice:
    mint: str
    price: Decimal
    currency: str
    source: str
    observed_at: str
    liquidity_usd: Decimal = None
    liquidity_source: str = None
    liquidity_observed_at: str = None

    def __post_init__(self):
        if not isinstance(self.mint, str) or not self.mint.strip():
            raise ValueError("Price needs a token mint.")
        object.__setattr__(self, "price", decimal_value(self.price, "Price"))
        if self.currency != PORTFOLIO_CURRENCY:
            raise ValueError("Prices must be converted to USD by a documented source before valuation.")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("Price source is required.")
        parse_timestamp(self.observed_at)
        if self.liquidity_usd is not None:
            object.__setattr__(
                self, "liquidity_usd",
                decimal_value(self.liquidity_usd, "USD liquidity", allow_zero=True),
            )
            if not isinstance(self.liquidity_source, str) or not self.liquidity_source.strip():
                raise ValueError("Liquidity source is required when liquidity is supplied.")
            parse_timestamp(self.liquidity_observed_at)
        elif self.liquidity_source is not None or self.liquidity_observed_at is not None:
            raise ValueError("Liquidity source/time cannot be supplied without a liquidity value.")

    def liquidity_age_seconds(self, now=None):
        if self.liquidity_usd is None:
            return None
        current = now or datetime.now(timezone.utc)
        if isinstance(current, str):
            current = parse_timestamp(current)
        return max(0, int((current - parse_timestamp(self.liquidity_observed_at)).total_seconds()))

    def age_seconds(self, now=None):
        current = now or datetime.now(timezone.utc)
        if isinstance(current, str):
            current = parse_timestamp(current)
        return max(0, int((current - parse_timestamp(self.observed_at)).total_seconds()))

    def is_fresh(self, *, max_age_seconds=60, now=None):
        if not isinstance(max_age_seconds, int) or isinstance(max_age_seconds, bool) or max_age_seconds < 0:
            raise ValueError("max_age_seconds must be a non-negative integer.")
        return self.age_seconds(now) <= max_age_seconds


class AverageCostLedger:
    """Track positions and cash flows; unknown basis remains unknown."""

    def __init__(self, currency=PORTFOLIO_CURRENCY):
        if currency != PORTFOLIO_CURRENCY:
            raise ValueError("Only USD portfolio valuation is currently supported.")
        self.currency = currency
        self.positions = {}
        self.events = []

    def _position(self, mint):
        if not isinstance(mint, str) or not mint.strip():
            raise ValueError("Token mint is required.")
        return self.positions.setdefault(mint, {
            "quantity": Decimal("0"),
            "cost_basis": Decimal("0"),
            "basis_complete": True,
        })

    @staticmethod
    def _allocated_cost(pos, qty):
        """Average-cost basis allocated to removing ``qty`` units.

        Removing the whole position allocates the entire remaining basis
        exactly (no division), so a full exit always reconciles to the
        cent-digit regardless of operand size or earlier rounding. A
        partial removal divides at operand resolution (see
        ``divide_decimal``); any rounding there stays in the residual
        basis and is settled by the eventual full exit.
        """
        if qty == pos["quantity"]:
            return pos["cost_basis"]
        return divide_decimal(
            exact_decimal_multiply(pos["cost_basis"], qty), pos["quantity"],
            min_precision=max(_significant_digits(pos["cost_basis"]),
                              _significant_digits(qty),
                              _significant_digits(pos["quantity"])))

    def buy(self, mint, quantity, unit_price, *, fee=0, fee_included=False,
            network_fee=0, timestamp=None):
        qty = decimal_value(quantity, "Quantity")
        price = decimal_value(unit_price, "Unit price")
        fee_value = decimal_value(fee, "Fee", allow_zero=True)
        network = decimal_value(network_fee, "Network fee", allow_zero=True)
        if not isinstance(fee_included, bool):
            raise ValueError("fee_included must be boolean.")
        total_cost = exact_decimal_multiply(qty, price)
        if not fee_included:
            total_cost = exact_decimal_add(total_cost, fee_value)
        total_cost = exact_decimal_add(total_cost, network)
        pos = self._position(mint)
        if pos["quantity"] > 0 and not pos["basis_complete"]:
            # Once unknown-cost units exist, average cost for the combined
            # fungible position cannot be reconstructed safely.
            pos["quantity"] = exact_decimal_add(pos["quantity"], qty)
        else:
            pos["quantity"] = exact_decimal_add(pos["quantity"], qty)
            pos["cost_basis"] = exact_decimal_add(pos["cost_basis"], total_cost)
        self.events.append({"type": "BUY", "mint": mint, "quantity": str(qty),
                            "cash_cost": str(total_cost), "currency": self.currency,
                            "timestamp": timestamp, "realized_pnl": "0"})
        return dict(self.events[-1])

    def sell(self, mint, quantity, unit_price, *, fee=0, fee_included=False,
             network_fee=0, timestamp=None):
        qty = decimal_value(quantity, "Quantity")
        price = decimal_value(unit_price, "Unit price")
        fee_value = decimal_value(fee, "Fee", allow_zero=True)
        network = decimal_value(network_fee, "Network fee", allow_zero=True)
        if not isinstance(fee_included, bool):
            raise ValueError("fee_included must be boolean.")
        pos = self._position(mint)
        if qty > pos["quantity"]:
            raise ValueError("Cannot sell more than the tracked position.")
        proceeds = exact_decimal_multiply(qty, price)
        if not fee_included:
            proceeds = exact_decimal_subtract(proceeds, fee_value)
        proceeds = exact_decimal_subtract(proceeds, network)
        if proceeds < 0:
            raise ValueError("Fees cannot exceed sale proceeds.")
        if pos["quantity"] == 0:
            raise ValueError("Cannot sell an empty position.")
        if pos["basis_complete"]:
            allocated_cost = self._allocated_cost(pos, qty)
            realized = exact_decimal_subtract(proceeds, allocated_cost)
            pos["cost_basis"] = exact_decimal_subtract(
                pos["cost_basis"], allocated_cost)
        else:
            allocated_cost = None
            realized = None
        pos["quantity"] = exact_decimal_subtract(pos["quantity"], qty)
        if pos["quantity"] == 0:
            pos["cost_basis"] = Decimal("0")
            pos["basis_complete"] = True
        event = {"type": "SELL", "mint": mint, "quantity": str(qty),
                 "cash_proceeds": str(proceeds), "currency": self.currency,
                 "allocated_cost_basis": None if allocated_cost is None else str(allocated_cost),
                 "realized_pnl": None if realized is None else str(realized),
                 "pnl_status": "unavailable_unknown_cost_basis" if realized is None else "calculated",
                 "timestamp": timestamp}
        self.events.append(event)
        return dict(event)

    def deposit(self, mint, quantity, *, unit_price=None, timestamp=None):
        qty = decimal_value(quantity, "Quantity")
        pos = self._position(mint)
        if unit_price is None:
            pos["basis_complete"] = False
        else:
            price = decimal_value(unit_price, "Unit price")
            if pos["quantity"] and not pos["basis_complete"]:
                pos["basis_complete"] = False
            else:
                pos["cost_basis"] = exact_decimal_add(
                    pos["cost_basis"], exact_decimal_multiply(qty, price))
        pos["quantity"] = exact_decimal_add(pos["quantity"], qty)
        event = {"type": "DEPOSIT", "mint": mint, "quantity": str(qty),
                 "trading_pnl": "0", "basis_status": "known" if unit_price is not None else "unknown",
                 "timestamp": timestamp}
        self.events.append(event)
        return dict(event)

    def airdrop(self, mint, quantity, *, timestamp=None):
        event = self.deposit(mint, quantity, unit_price=None, timestamp=timestamp)
        event["type"] = "AIRDROP"
        self.events[-1]["type"] = "AIRDROP"
        return event

    def withdrawal(self, mint, quantity, *, timestamp=None):
        qty = decimal_value(quantity, "Quantity")
        pos = self._position(mint)
        if qty > pos["quantity"]:
            raise ValueError("Cannot withdraw more than the tracked position.")
        # A withdrawal is not a trading sale and realizes no P&L.
        if pos["quantity"] and pos["basis_complete"]:
            allocated = self._allocated_cost(pos, qty)
            pos["cost_basis"] = exact_decimal_subtract(
                pos["cost_basis"], allocated)
        pos["quantity"] = exact_decimal_subtract(pos["quantity"], qty)
        if pos["quantity"] == 0:
            pos["cost_basis"] = Decimal("0")
            pos["basis_complete"] = True
        event = {"type": "WITHDRAWAL", "mint": mint, "quantity": str(qty), "trading_pnl": "0",
                 "timestamp": timestamp}
        self.events.append(event)
        return dict(event)

    def internal_transfer(self, mint, quantity, *, from_wallet, to_wallet, timestamp=None):
        qty = decimal_value(quantity, "Quantity")
        if not from_wallet or not to_wallet or from_wallet == to_wallet:
            raise ValueError("Internal transfer needs distinct source and destination wallets.")
        if qty > self._position(mint)["quantity"]:
            raise ValueError("Cannot transfer more than the tracked position.")
        event = {"type": "INTERNAL_TRANSFER", "mint": mint, "quantity": str(qty),
                 "from_wallet": from_wallet, "to_wallet": to_wallet, "trading_pnl": "0",
                 "timestamp": timestamp}
        self.events.append(event)
        return dict(event)

    def unrealized_pnl(self, mint, market_price, *, max_age_seconds=60, now=None):
        pos = self._position(mint)
        if not isinstance(market_price, MarketPrice) or market_price.mint != mint:
            return {"pnl": None, "status": "price_unavailable", "currency": self.currency}
        age = market_price.age_seconds(now)
        if age > max_age_seconds:
            return {"pnl": None, "status": "stale_price", "currency": self.currency,
                    "price_age_seconds": age, "price_source": market_price.source}
        if not pos["basis_complete"]:
            return {"pnl": None, "status": "unknown_cost_basis", "currency": self.currency,
                    "price_age_seconds": age, "price_source": market_price.source}
        value = exact_decimal_multiply(pos["quantity"], market_price.price)
        pnl = exact_decimal_subtract(value, pos["cost_basis"])
        return {"pnl": str(pnl), "market_value": str(value), "cost_basis": str(pos["cost_basis"]),
                "currency": self.currency, "status": "calculated",
                "price_age_seconds": age, "price_source": market_price.source,
                "price_timestamp": market_price.observed_at}

    def snapshot(self, mint):
        pos = self._position(mint)
        return {"mint": mint, "quantity": str(pos["quantity"]),
                "cost_basis": str(pos["cost_basis"]) if pos["basis_complete"] else None,
                "basis_complete": pos["basis_complete"], "currency": self.currency,
                "cost_basis_method": COST_BASIS_METHOD}



def realized_pnl_from_fills(fills):
    """Rebuild realized average-cost P&L from a chronological fill sequence."""
    ledger = AverageCostLedger()
    by_mint = {}
    for fill in fills:
        if not isinstance(fill, dict):
            continue
        side = fill.get("side")
        mint = fill.get("asset_mint")
        quantity = fill.get("quantity")
        price = fill.get("execution_price")
        fee = fill.get("fee", "0")
        network = fill.get("network_cost", "0")
        timestamp = fill.get("created_at")
        if side == "BUY":
            ledger.buy(mint, quantity, price, fee=fee, network_fee=network,
                       timestamp=timestamp)
        elif side == "SELL":
            tracked = Decimal(ledger.snapshot(mint)["quantity"])
            sold = decimal_value(quantity, "Quantity")
            if sold > tracked:
                ledger.deposit(mint, exact_decimal_subtract(sold, tracked),
                               unit_price=None, timestamp=timestamp)
            event = ledger.sell(mint, quantity, price, fee=fee, network_fee=network,
                                timestamp=timestamp)
            item = by_mint.setdefault(mint, {"pnl": Decimal("0"), "complete": True})
            if event["realized_pnl"] is None:
                item["complete"] = False
            else:
                item["pnl"] = exact_decimal_add(
                    item["pnl"], Decimal(event["realized_pnl"]))
        else:
            raise ValueError("Fill side must be BUY or SELL.")
    return {
        mint: {"pnl": str(item["pnl"]) if item["complete"] else None,
               "status": "calculated" if item["complete"] else "unknown_cost_basis",
               "currency": PORTFOLIO_CURRENCY}
        for mint, item in sorted(by_mint.items())
    }
