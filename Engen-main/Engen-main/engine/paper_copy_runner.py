"""Create deduplicated paper orders from verified monitored-wallet swap candidates.

This module never signs or broadcasts blockchain transactions. It only queues
paper orders. Execution is deliberately deferred until a trusted market-price
and liquidity provider is connected.
"""
import os
import threading
import weakref
from pathlib import Path
from datetime import datetime, timezone
from decimal import Decimal

from engine.paper_simulator import PaperSimulator
from engine.pnl import (
    divide_decimal, exact_decimal_abs, exact_decimal_add,
    exact_decimal_divide_by_power_of_ten, exact_decimal_multiply,
    exact_decimal_subtract, exact_decimal_sum,
)
from engine.market_data import fetch_market_price
from engine.transaction_analysis import WRAPPED_SOL_MINT

# --- Price snapshot cache (Round 4 latency fix) ---------------------------
# fetch_market_price is a network call (HTTPS, 8 s timeout) and previously ran
# once per pending order inside the execution window, sequentially, so one
# slow endpoint stalled every order behind it. The provider result depends
# only on the mint, so one fetched snapshot can serve every pending order for
# that mint. Snapshots are cached per runner (simulator) instance, in memory
# only, for at most PRICE_CACHE_TTL_SECONDS.
PRICE_CACHE_TTL_SECONDS = 2.0
# Freshness/liquidity limits execute_order enforces (see its call site
# below). A cached snapshot is reused only while it would still pass those
# same checks at execution time; when in doubt, the price is refetched
# instead. The minimum liquidity is defined once here and shared by the
# execute_order call and the cache validation, so the two cannot drift.
_EXECUTION_MAX_PRICE_AGE_SECONDS = 60
_EXECUTION_MAX_LIQUIDITY_AGE_SECONDS = 60
_EXECUTION_MIN_LIQUIDITY_USD = 10000


def _price_usable_at(market_price, moment):
    """True only if `market_price` passes execute_order's checks at `moment`.

    That includes the minimum-liquidity check: a snapshot below the minimum
    is rejected by execute_order on every order, so caching it would block
    any refetch that could discover a better pool for the whole TTL.
    """
    try:
        if not market_price.is_fresh(
            max_age_seconds=_EXECUTION_MAX_PRICE_AGE_SECONDS, now=moment
        ):
            return False
        liquidity_age = market_price.liquidity_age_seconds(moment)
        if liquidity_age is not None and liquidity_age > _EXECUTION_MAX_LIQUIDITY_AGE_SECONDS:
            return False
        liquidity_usd = market_price.liquidity_usd
    except Exception:
        return False
    return liquidity_usd is not None and liquidity_usd >= _EXECUTION_MIN_LIQUIDITY_USD


class PriceSnapshotCache:
    """In-memory mint -> (MarketPrice, fetch time, provider) cache with a short TTL.

    Only successful, currently-usable snapshots are stored: a failed fetch
    (exception/None) or an already-stale snapshot never poisons the cache.
    Each entry is bound to the price provider that produced it: a lookup
    naming a different provider is a miss, so a run never silently serves
    one provider's prices as another's. `clock` is a callable returning an
    aware datetime; injectable for tests, following the module's existing
    dependency-injection style (simulator / price_provider parameters on
    execute_pending_paper_orders).
    """

    def __init__(self, ttl_seconds=PRICE_CACHE_TTL_SECONDS, clock=None):
        try:
            ttl = float(ttl_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError("Price cache TTL must be a number of seconds.") from exc
        if ttl < 0:
            raise ValueError("Price cache TTL must be non-negative.")
        self.ttl_seconds = ttl
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._entries = {}
        self._lock = threading.Lock()

    def now(self):
        return self.clock()

    def get(self, mint, provider=None):
        """Return the cached price for `mint`, or None on miss/expiry/staleness.

        When `provider` is given and the entry was produced by a different
        provider, it is a miss (the stale-provider entry is dropped; the
        caller's refetch replaces it via `put`).
        """
        moment = self.clock()
        with self._lock:
            entry = self._entries.get(mint)
            if entry is None:
                return None
            market_price, fetched_at, entry_provider = entry
            if (
                provider is not None
                and entry_provider is not None
                and entry_provider is not provider
            ):
                del self._entries[mint]
                return None
            cache_age = (moment - fetched_at).total_seconds()
            if cache_age < 0 or cache_age > self.ttl_seconds:
                del self._entries[mint]
                return None
            if not _price_usable_at(market_price, moment):
                # TTL alone is not enough: the underlying snapshot may have
                # been observed well before it was fetched, so its combined
                # age can exceed execute_order's freshness limit first.
                del self._entries[mint]
                return None
            return market_price

    def put(self, mint, market_price, provider=None):
        """Store a successful fetch; stale or mismatched snapshots are not cached."""
        if market_price is None or getattr(market_price, "mint", None) != mint:
            return
        fetched_at = self.clock()
        if not _price_usable_at(market_price, fetched_at):
            return
        with self._lock:
            self._entries[mint] = (market_price, fetched_at, provider)


# One cache per simulator instance (the runner's effective instance), held
# weakly so caches die with their simulator. The production simulator is a
# module-level singleton, so its cache persists across monitor scans.
_PRICE_CACHES = weakref.WeakKeyDictionary()
_PRICE_CACHES_LOCK = threading.Lock()


def _price_cache_for(simulator, *, ttl_seconds=None, clock=None):
    """Return the cache bound to `simulator`, or a per-call cache if unkeyable."""
    try:
        with _PRICE_CACHES_LOCK:
            cache = _PRICE_CACHES.get(simulator)
            if cache is None:
                cache = PriceSnapshotCache(
                    ttl_seconds=PRICE_CACHE_TTL_SECONDS if ttl_seconds is None else ttl_seconds,
                    clock=clock,
                )
                _PRICE_CACHES[simulator] = cache
                return cache
    except TypeError:
        # A simulator double that cannot be weakly referenced / hashed still
        # gets within-run deduplication from a throwaway cache. Note: for
        # such doubles cross-run caching is silently lost — every run starts
        # with an empty cache, so the provider is called again each run.
        return PriceSnapshotCache(
            ttl_seconds=PRICE_CACHE_TTL_SECONDS if ttl_seconds is None else ttl_seconds,
            clock=clock,
        )
    if ttl_seconds is not None:
        cache.ttl_seconds = float(ttl_seconds)
    if clock is not None:
        cache.clock = clock
    return cache

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PAPER_SIMULATOR_DB = Path(
    os.environ.get(
        "PAPER_SIMULATOR_DB",
        str(PROJECT_ROOT / "data" / "paper_simulator.db"),
    )
)
_SIMULATOR = None
PAPER_SIMULATOR_LOCK = threading.RLock()


def get_paper_simulator():
    """Return the one persistent simulator shared by dashboard and monitor."""
    global _SIMULATOR
    with PAPER_SIMULATOR_LOCK:
        if _SIMULATOR is None:
            _SIMULATOR = PaperSimulator(db_path=PAPER_SIMULATOR_DB)
        return _SIMULATOR


def _human_amount(change):
    """Convert an integer base-unit delta to token units without float math."""
    raw = change.get("delta_amount")
    decimals = change.get("decimals")
    if (
        not isinstance(raw, str)
        or not (raw[1:].isdigit() if raw.startswith("-") else raw.isdigit())
        or not isinstance(decimals, int)
        or isinstance(decimals, bool)
        or not 0 <= decimals <= 30
    ):
        return None
    return exact_decimal_divide_by_power_of_ten(Decimal(raw), decimals)

def _aggregate_wallet_mint_changes(changes, wallet_address, mint, *, source):
    """Aggregate one wallet/mint's account deltas without mixing SOL representations."""
    matches = [
        item for item in changes
        if isinstance(item, dict)
        and item.get("owner") == wallet_address
        and item.get("mint") == mint
        and (
            (source == "native_sol" and item.get("source") == "native_sol")
            or (source == "spl" and item.get("source") != "native_sol")
        )
    ]
    if not matches:
        return None
    decimals = {item.get("decimals") for item in matches}
    if len(decimals) != 1:
        return None
    decimal_count = next(iter(decimals))
    if not isinstance(decimal_count, int) or isinstance(decimal_count, bool) or not 0 <= decimal_count <= 30:
        return None

    def raw_integer(value):
        if not isinstance(value, str):
            return None
        if value.startswith("-"):
            return int(value) if value[1:].isdigit() else None
        return int(value) if value.isdigit() else None

    deltas = [raw_integer(item.get("delta_amount")) for item in matches]
    if any(value is None for value in deltas):
        return None
    aggregate = {
        "owner": wallet_address,
        "mint": mint,
        "decimals": decimal_count,
        "delta_amount": str(sum(deltas)),
        "source": "native_sol" if source == "native_sol" else "spl",
    }
    for field in ("pre_amount", "post_amount"):
        values = [raw_integer(item.get(field)) for item in matches]
        aggregate[field] = str(sum(values)) if all(value is not None for value in values) else None
    return aggregate

def _source_order_number(value):
    """Return an int slot/block-time for ordering, or None if absent/invalid."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _pending_execution_sort_key(indexed_order):
    """Execution ordering key: queue time first, source order as refinement.

    PRIMARY is the order's created_at — its queue time, the one timeline
    every order has, and when the runner observed/queued the source trade.
    SECONDARY is (source_slot, source_block_time) with None sorting last
    per field: it refines the order of orders queued in the same scan /
    backlog batch (equal created_at) by true source order, so e.g. a
    same-scan 50% sell still executes before a same-scan 100% sell.
    TERTIARY is the original insertion index, a stable final tiebreak.

    Orders without source fields are ordered by their created_at. For
    normally-queued orders (queue_paper_orders stamps created_at when it
    queues the order) that matches arrival order; insertion order is NOT
    guaranteed when created_at is non-monotonic with insertion (backdated
    or replayed orders, clock steps) — queue time wins by design, so an
    earlier-queued unslotted BUY executes before a later-queued slotted
    SELL instead of every slotted order outranking every unslotted one.
    """
    index, order = indexed_order
    details = order.get("details") or {}
    slot = _source_order_number(details.get("source_slot"))
    block_time = _source_order_number(details.get("source_block_time"))
    created_at = order.get("created_at")
    return (
        created_at if isinstance(created_at, str) else "",
        slot is None, slot if slot is not None else 0,
        block_time is None, block_time if block_time is not None else 0,
        index,
    )


def _eligible_sell_base(simulator, order, owned_quantity):
    """E4: the position a source SELL's fraction legitimately applies to.

    The eligible base is the balance attributable to fills from source
    slots strictly before this SELL's source slot, plus any opening /
    unattributed position (balances that did not come from a tracked
    fill, e.g. the simulator's initial virtual assets — those predate
    every source slot). Fills from later source slots never enlarge it.
    The result is clamped to [0, current balance]. Fills evicted by the
    demo-history cap keep their true source slot via the simulator's
    persisted slot-attribution aggregate (consulted below): eviction is
    FIFO by fill order, not slot order, so letting an evicted fill
    collapse into the opening bucket would let a later-slot BUY that
    happened to fill early enlarge an earlier SELL's base.
    """
    details = order.get("details") or {}
    sell_slot = _source_order_number(details.get("source_slot"))
    if sell_slot is None:
        return owned_quantity
    mint = order.get("asset_mint")
    orders_by_id = getattr(simulator, "orders", {}) or {}
    # D3: collect and sum exactly; plain Decimal += would round totals
    # carrying >28 significant digits and could overstate the base.
    total_buys, total_sells, prior_buys, prior_sells = [], [], [], []
    for fill in getattr(simulator, "fills", []) or []:
        if fill.get("asset_mint") != mint:
            continue
        fill_order = orders_by_id.get(fill.get("order_id")) or {}
        fill_details = fill_order.get("details") or {}
        fill_slot = _source_order_number(fill_details.get("source_slot"))
        try:
            quantity = Decimal(str(fill.get("quantity")))
        except Exception:
            continue
        # A fill with no source slot carries no ordering evidence against
        # this SELL; legacy/manual fills are treated as predating it.
        is_prior = fill_slot is None or fill_slot < sell_slot
        if fill.get("side") == "BUY":
            total_buys.append(quantity)
            if is_prior:
                prior_buys.append(quantity)
        elif fill.get("side") == "SELL":
            total_sells.append(quantity)
            if is_prior:
                prior_sells.append(quantity)
    # Evicted fills are counted exactly like retained fills, at their
    # true source slot, via the simulator's slot-attribution aggregate.
    attribution_fn = getattr(simulator, "slot_attribution", None)
    if callable(attribution_fn):
        try:
            attribution = attribution_fn(mint) or []
        except Exception:
            attribution = []
        for attr_slot, attr_side, attr_quantity in attribution:
            attr_slot = _source_order_number(attr_slot)
            if attr_slot is None:
                continue
            try:
                attr_quantity = Decimal(str(attr_quantity))
            except Exception:
                continue
            is_prior = attr_slot < sell_slot
            if attr_side == "BUY":
                total_buys.append(attr_quantity)
                if is_prior:
                    prior_buys.append(attr_quantity)
            elif attr_side == "SELL":
                total_sells.append(attr_quantity)
                if is_prior:
                    prior_sells.append(attr_quantity)
    opening = exact_decimal_subtract(
        owned_quantity,
        exact_decimal_subtract(exact_decimal_sum(total_buys),
                               exact_decimal_sum(total_sells)))
    eligible = exact_decimal_subtract(
        exact_decimal_add(opening, exact_decimal_sum(prior_buys)),
        exact_decimal_sum(prior_sells))
    if eligible < 0:
        return Decimal("0")
    return min(eligible, owned_quantity)


def execute_pending_paper_orders(wallet_address=None, simulator=None, price_provider=None,
                                 *, price_cache=None, price_cache_ttl_seconds=None, clock=None):
    """Retry queued automatic paper orders using fresh public market snapshots.

    Prices come from a per-simulator PriceSnapshotCache (see
    PRICE_CACHE_TTL_SECONDS): within a run, and across runs inside the TTL,
    one provider call serves every pending order for the same mint. An
    explicit `price_cache`, `price_cache_ttl_seconds`, or `clock` (a callable
    returning an aware datetime) may be injected, e.g. by tests.
    """
    simulator = simulator or get_paper_simulator()
    price_provider = price_provider or fetch_market_price
    if price_cache is None:
        price_cache = _price_cache_for(
            simulator, ttl_seconds=price_cache_ttl_seconds, clock=clock
        )
    elif clock is not None:
        price_cache.clock = clock
    if price_cache_ttl_seconds is not None:
        price_cache.ttl_seconds = float(price_cache_ttl_seconds)
    now = price_cache.now().isoformat()
    outcomes = []

    pending = []
    for index, order in enumerate(list(simulator.orders.values())):
        details = order.get("details") or {}
        if (
            order.get("status") != "CREATED"
            or details.get("origin") != "AUTOMATIC_WALLET_COPY"
            or (wallet_address is not None and details.get("source_wallet") != wallet_address)
        ):
            continue
        pending.append((index, order))
    pending.sort(key=_pending_execution_sort_key)

    for _index, order in pending:
        # A previous fill in this same scan may have refreshed the
        # simulator's in-memory state from the DB (cross-instance sync in
        # PaperSimulator.execute_order), replacing its order dicts. Rebind
        # to the simulator's current dict for this order_id so the sell
        # quantity recalculation below mutates the object execute_order
        # will actually read, not a stale snapshot.
        order = simulator.orders.get(order.get("order_id"), order)
        details = order.get("details") or {}
        if order.get("side") == "SELL":
            fraction_raw = details.get("source_sell_fraction")
            try:
                sell_fraction = Decimal(str(fraction_raw))
            except Exception:
                sell_fraction = Decimal("0")
            owned_quantity = Decimal(str(simulator.balances.get(order.get("asset_mint"), "0")))
            if not sell_fraction.is_finite() or sell_fraction <= 0 or sell_fraction > 1:
                outcomes.append({
                    "order_id": order.get("order_id"),
                    "signal_id": order.get("signal_id"),
                    "status": "WAITING_FOR_POSITION",
                    "reason": "Source sell fraction is unavailable or invalid; no paper sell was executed.",
                })
                continue
            if owned_quantity <= 0:
                outcomes.append({
                    "order_id": order.get("order_id"),
                    "signal_id": order.get("signal_id"),
                    "status": "WAITING_FOR_POSITION",
                    "reason": "No copied token position is currently held; sell remains queued.",
                })
                continue
            # E4 + E5: pin the eligible base on the FIRST attempt and size
            # every retry from that persisted snapshot — never from the
            # live balance again. A later source BUY filling while this
            # SELL waits for market data must not enlarge what it sells,
            # and amounts already reserved by earlier live SELL orders
            # are subtracted from the base (their encumbrance is not this
            # order's to sell). eligible_quantity is pinned even when the
            # base is momentarily fully reserved; pinned_base_quantity is
            # only fixed once a positive quantity is resolved.
            if details.get("eligible_quantity") is not None:
                try:
                    eligible_quantity = Decimal(str(details["eligible_quantity"]))
                except Exception:
                    eligible_quantity = _eligible_sell_base(
                        simulator, order, owned_quantity)
            else:
                eligible_quantity = _eligible_sell_base(
                    simulator, order, owned_quantity)
            if details.get("pinned_base_quantity") is not None:
                try:
                    pinned_base = Decimal(str(details["pinned_base_quantity"]))
                except Exception:
                    pinned_base = None
            else:
                pinned_base = None
            if pinned_base is None:
                others_reserved = Decimal("0")
                reserved_fn = getattr(simulator, "reserved_balance", None)
                if callable(reserved_fn):
                    try:
                        others_reserved = Decimal(str(reserved_fn(
                            order.get("asset_mint"),
                            exclude_order_id=order.get("order_id"))))
                    except Exception:
                        others_reserved = Decimal("0")
                pinned_base = exact_decimal_subtract(eligible_quantity, others_reserved)
                if pinned_base < 0:
                    pinned_base = Decimal("0")
            resolved_quantity = exact_decimal_multiply(sell_fraction, pinned_base)
            if resolved_quantity <= 0:
                order["details"] = {
                    **details, "eligible_quantity": str(eligible_quantity)}
                simulator._persist(order)
                outcomes.append({
                    "order_id": order.get("order_id"),
                    "signal_id": order.get("signal_id"),
                    "status": "WAITING_FOR_POSITION",
                    "reason": "Eligible position is fully reserved by earlier sell orders; sell remains queued.",
                })
                continue
            if resolved_quantity > owned_quantity:
                resolved_quantity = owned_quantity
            order["quantity"] = str(resolved_quantity)
            order["details"] = {
                **details,
                "eligible_quantity": str(eligible_quantity),
                "pinned_base_quantity": str(pinned_base),
            }
            simulator._persist(order)
        market_price = price_cache.get(order.get("asset_mint"), provider=price_provider)
        if market_price is None:
            try:
                market_price = price_provider(order.get("asset_mint"))
            except Exception:
                market_price = None
            if market_price is not None:
                # Failures are never cached (put ignores None/stale results),
                # so a later run retries the provider exactly as before.
                price_cache.put(
                    order.get("asset_mint"), market_price, provider=price_provider
                )
        if market_price is None:
            outcomes.append({
                "order_id": order.get("order_id"),
                "signal_id": order.get("signal_id"),
                "status": "WAITING_FOR_MARKET_DATA",
                "reason": "No usable public USD price/liquidity snapshot; order remains queued.",
            })
            continue
        try:
            result = simulator.execute_order(
                order["order_id"],
                market_price,
                now=now,
                max_price_age_seconds=_EXECUTION_MAX_PRICE_AGE_SECONDS,
                slippage_bps=50,
                fee_bps=10,
                min_liquidity_usd=_EXECUTION_MIN_LIQUIDITY_USD,
                max_liquidity_age_seconds=_EXECUTION_MAX_LIQUIDITY_AGE_SECONDS,
                require_liquidity=True,
            )
        except Exception:
            outcomes.append({
                "order_id": order.get("order_id"),
                "signal_id": order.get("signal_id"),
                "status": "EXECUTION_ERROR",
                "reason": "Paper execution failed; no real transaction was sent.",
            })
            continue
        outcomes.append({
            "order_id": order.get("order_id"),
            "signal_id": order.get("signal_id"),
            "status": result.get("status", "UNKNOWN"),
            "reason": result.get("reason"),
        })
    return outcomes


def queue_paper_orders(wallet_address, results, simulator=None, allowed_sides="BOTH", copy_settings=None):
    """Queue conservative paper-copy orders; buys use virtual USD sizing and sells are position-capped."""
    if not isinstance(allowed_sides, str) or allowed_sides.upper() not in ("BUY", "SELL", "BOTH", "NONE"):
        raise ValueError("allowed_sides must be BUY, SELL, BOTH, or NONE")
    mode = allowed_sides.upper()
    allowed = {"BUY", "SELL"} if mode == "BOTH" else ({mode} if mode in ("BUY", "SELL") else set())
    if not isinstance(wallet_address, str) or not wallet_address.strip():
        raise ValueError("A monitored public wallet address is required.")
    if not isinstance(results, list):
        raise ValueError("Monitor results must be a list.")
    simulator = simulator or get_paper_simulator()
    settings = copy_settings if isinstance(copy_settings, dict) else {}
    sizing_mode = settings.get("sizing_mode", "SOURCE_PERCENT")
    aliases = {"FIXED_PERCENTAGE": "SOURCE_PERCENT", "FIXED_AMOUNT": "FIXED_USD",
               "MIRROR_BUY_SELL_AMOUNT": "MIRROR_AMOUNT"}
    sizing_mode = aliases.get(sizing_mode, sizing_mode)
    if sizing_mode not in ("SOURCE_PERCENT", "FIXED_USD", "MIRROR_AMOUNT"):
        raise ValueError("sizing_mode must be SOURCE_PERCENT, FIXED_USD, or MIRROR_AMOUNT")
    try:
        sizing_value = Decimal(str(settings.get("sizing_value", 5 if sizing_mode == "SOURCE_PERCENT" else 10)))
        max_buy_usd = settings.get("max_buy_usd", "10")
        max_buy_usd = None if max_buy_usd in (None, "") else Decimal(str(max_buy_usd))
    except Exception as exc:
        raise ValueError("Sizing and maximum BUY values must be valid numbers.") from exc
    if not sizing_value.is_finite() or sizing_value <= 0:
        raise ValueError("sizing_value must be a positive finite number.")
    if sizing_mode == "SOURCE_PERCENT" and sizing_value >= 100:
        raise ValueError("Fixed percentage must be greater than 0 and less than 100.")
    if sizing_mode == "FIXED_USD" and sizing_value > Decimal("1000000"):
        raise ValueError("Fixed USD paper size exceeds the safety limit.")
    if max_buy_usd is not None and (
        not max_buy_usd.is_finite() or max_buy_usd <= 0 or max_buy_usd > Decimal("1000000")
    ):
        raise ValueError("Maximum BUY amount must be positive and at most $1,000,000.")
    queued = []

    for result in results:
        if not isinstance(result, dict):
            continue
        signature = result.get("signature")
        observation = result.get("signature_observation")
        signal = result.get("trade_signal")
        if (
            not isinstance(signature, str) or not signature.strip()
            or not isinstance(observation, dict)
            or observation.get("confirmation_status") not in ("confirmed", "finalized")
            or result.get("status") != "success"
            or result.get("metadata_complete") is not True
            or not isinstance(result.get("signers"), list)
            or wallet_address not in result.get("signers", [])
            or not isinstance(signal, dict)
            or signal.get("classification") not in ("BUY_CANDIDATE", "SELL_CANDIDATE")
        ):
            continue

        asset_mints = signal.get("asset_mints")
        quote_mints = signal.get("quote_mints")
        changes = result.get("token_balance_changes")
        if (
            not isinstance(asset_mints, list) or len(asset_mints) != 1
            or not isinstance(quote_mints, list) or len(quote_mints) != 1
            or not isinstance(changes, list)
        ):
            continue

        asset_mint, quote_mint = asset_mints[0], quote_mints[0]
        # A wallet can hold the same mint in multiple token accounts. Aggregate
        # those account-level deltas before deciding whether this is a copyable swap.
        # Never mix native SOL movement with wrapped-SOL SPL-token movement.
        asset_change = _aggregate_wallet_mint_changes(
            changes, wallet_address, asset_mint, source="spl"
        )
        if quote_mint == WRAPPED_SOL_MINT:
            native_quote = _aggregate_wallet_mint_changes(
                changes, wallet_address, quote_mint, source="native_sol"
            )
            quote_change = native_quote or _aggregate_wallet_mint_changes(
                changes, wallet_address, quote_mint, source="spl"
            )
        else:
            quote_change = _aggregate_wallet_mint_changes(
                changes, wallet_address, quote_mint, source="spl"
            )
        if asset_change is None or quote_change is None:
            continue
        asset_amount = _human_amount(asset_change)
        quote_amount = _human_amount(quote_change)
        if asset_amount is None or quote_amount is None:
            continue
        side = "BUY" if signal["classification"] == "BUY_CANDIDATE" else "SELL"
        if (side == "BUY" and (asset_amount <= 0 or quote_amount >= 0)) or (
            side == "SELL" and (asset_amount >= 0 or quote_amount <= 0)
        ):
            continue
        if side not in allowed:
            continue

        source_quantity = exact_decimal_abs(asset_amount)
        target_notional_usd = None
        if side == "BUY":
            balances = getattr(simulator, "balances", {})
            virtual_usd = balances.get("USD") if isinstance(balances, dict) else None
            if virtual_usd is None:
                # A real PaperSimulator must have an explicit virtual USD balance.
                # Lightweight test doubles without balances may still validate queue logic.
                if hasattr(simulator, "balances"):
                    continue
            else:
                virtual_usd = Decimal(str(virtual_usd))
                if virtual_usd <= 0:
                    continue
            # E5: size and cap BUYs against the UNRESERVED cash, so two
            # BUYs queued in one scan are not both sized off the same
            # balance (the first order's reservation encumbers its target
            # the moment it is created). Simulators without reservation
            # support (test doubles) fall back to the raw balance.
            sizing_cash = virtual_usd
            available_fn = getattr(simulator, "available_balance", None)
            if virtual_usd is not None and callable(available_fn):
                try:
                    sizing_cash = Decimal(str(available_fn("USD")))
                except Exception:
                    sizing_cash = virtual_usd
                if sizing_cash <= 0:
                    continue
            if sizing_mode == "SOURCE_PERCENT":
                if virtual_usd is None:
                    continue
                target_notional_usd = exact_decimal_divide_by_power_of_ten(
                    exact_decimal_multiply(sizing_cash, sizing_value), 2)
            elif sizing_mode == "FIXED_USD":
                target_notional_usd = sizing_value
            else:
                # Only USDC/USDT notionals are safely interpretable as USD here.
                stable_quote_mints = {
                    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
                }
                if quote_mint not in stable_quote_mints:
                    continue
                target_notional_usd = exact_decimal_abs(quote_amount)
            if max_buy_usd is not None:
                target_notional_usd = min(target_notional_usd, max_buy_usd)
            if virtual_usd is not None:
                target_notional_usd = min(target_notional_usd, sizing_cash)
            if target_notional_usd <= 0:
                continue
            order_quantity = Decimal("1")  # simulator converts the USD target using a fresh price
        else:
            # Sell in proportion to the source wallet's observed position reduction,
            # capped at the entire remaining paper position. Never apply BUY sizing to SELL.
            pre_source_amount = asset_change.get("pre_amount")
            if pre_source_amount is None:
                continue
            source_before = _human_amount({
                "delta_amount": str(pre_source_amount),
                "decimals": asset_change.get("decimals"),
            })
            if source_before is None or not source_before.is_finite() or source_before <= 0 or source_quantity > source_before:
                continue
            sell_fraction = divide_decimal(source_quantity, source_before)
            if sell_fraction <= 0 or sell_fraction > 1:
                continue
            # Resolve quantity at execution time, after earlier queued BUYs have had
            # a chance to fill. This prevents same-scan BUY→SELL signals from being lost.
            order_quantity = Decimal("1")

        signal_id = f"wallet-copy:{wallet_address}:{signature}"
        created_at = datetime.now(timezone.utc).isoformat()
        order = simulator.create_order(
            signal_id=signal_id, side=side, asset_mint=asset_mint,
            quantity=str(order_quantity), quote_mint="USD", created_at=created_at,
            details={
                "sizing_mode": sizing_mode if side == "BUY" else "SOURCE_POSITION_REDUCTION",
                "sizing_value": str(sizing_value) if side == "BUY" else None,
                "target_notional_usd": str(target_notional_usd) if target_notional_usd is not None else None,
                "max_buy_usd": str(max_buy_usd) if max_buy_usd is not None else None,
                "source_asset_quantity": str(source_quantity),
                "source_asset_pre_amount": asset_change.get("pre_amount"),
                "source_asset_post_amount": asset_change.get("post_amount"),
                "source_sell_fraction": str(sell_fraction) if side == "SELL" else None,
                "origin": "AUTOMATIC_WALLET_COPY",
                "source_quote_mint": quote_mint,
                "source_quote_amount": str(exact_decimal_abs(quote_amount)),
                "source_wallet": wallet_address,
                "source_signature": signature,
                "source_slot": observation.get("slot"),
                "source_block_time": observation.get("block_time"),
                "source_classification": signal["classification"],
                "execution_state": "AWAITING_VERIFIED_MARKET_DATA",
                "real_trading": False,
                "transaction_broadcast": False,
            },
        )
        if order.get("status") == "DUPLICATE":
            continue
        queued.append({
            "signature": signature, "order_id": order.get("order_id"), "side": side,
            "asset_mint": asset_mint, "quantity": str(order_quantity),
            "sizing_mode": sizing_mode if side == "BUY" else "SOURCE_POSITION_REDUCTION",
            "sizing_value": str(sizing_value) if side == "BUY" else None,
            "target_notional_usd": str(target_notional_usd) if target_notional_usd is not None else None,
            "source_quote_mint": quote_mint, "status": order.get("status"),
            "execution_state": "AWAITING_VERIFIED_MARKET_DATA",
        })
    return queued
