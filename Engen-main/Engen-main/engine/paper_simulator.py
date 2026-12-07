"""Deterministic paper-only order simulator. Contains no RPC or transaction-signing code."""
import json
import sqlite3
import uuid
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from engine.pnl import (
    MarketPrice, decimal_value, divide_decimal, exact_decimal_add,
    exact_decimal_divide_by_power_of_ten, exact_decimal_multiply,
    exact_decimal_negate, exact_decimal_subtract, exact_decimal_sum,
    parse_timestamp, round_decimal_to_precision,
)


def _source_slot_number(value):
    """Return an int source slot for attribution, or None if absent/invalid.

    Mirrors paper_copy_runner._source_order_number; duplicated here to
    avoid an import cycle (the runner imports this module, not vice versa).
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


# Signal-consumption policy (D2): a signal_id is consumed only while its
# order is live or filled. An order that ends REJECTED or CANCELLED does
# NOT permanently consume its signal_id: calling create_order again with
# the same signal_id reactivates the same persisted row (same order_id)
# back to an executable CREATED state with the new quantity/details, and
# execute_order can then fill it exactly once. Signals whose orders are
# CREATED (including WAITING_FOR_MARKET_DATA retries, which stay CREATED)
# or FILLED remain duplicates. _initialize rebuilds processed_signals
# using exactly this rule so the policy is consistent across a reopen.
_RETRYABLE_ORDER_STATUSES = frozenset({"REJECTED", "CANCELLED"})

# Terminal persisted statuses: once an order reaches one of these in the
# database, no persist from any instance may overwrite it (except the
# sanctioned create_order reactivation of a REJECTED/CANCELLED row back
# to CREATED — see _persist's allow_reactivation).
_TERMINAL_ORDER_STATUSES = frozenset({"FILLED", "CANCELLED", "REJECTED"})


class _DuplicateSignalError(Exception):
    """The signal_id already has a live/filled order in the database."""


class _ReactivatableSignalError(Exception):
    """The signal_id's persisted order is REJECTED/CANCELLED (retryable)."""

    def __init__(self, order_id):
        super().__init__(order_id)
        self.order_id = order_id


class _OrderTerminalStateError(Exception):
    """The order's persisted status is terminal (FILLED/CANCELLED/REJECTED).

    Raised by _persist when a stale instance tries to persist over a
    terminal row it did not set. Callers refresh from the DB and return
    their standard REJECTED-shaped result instead of overwriting the
    terminal status or writing a fill/balance delta.
    """

    def __init__(self, order_id, persisted_status):
        super().__init__(order_id, persisted_status)
        self.order_id = order_id
        self.persisted_status = persisted_status


class _OrderAlreadyFilledError(_OrderTerminalStateError):
    """The order already has a persisted fill; it is terminal."""

    def __init__(self, order_id):
        super().__init__(order_id, "FILLED")


class _InsufficientPersistedBalanceError(Exception):
    """Applying a fill's deltas to the persisted balances would go negative."""


# Sann's demo-history requirement: only the latest 100 history entries are
# kept (FIFO — a new entry pushes out the oldest). Fills evicted by this cap
# are folded into a persisted per-mint PnL checkpoint (see
# simulator_pnl_checkpoint) so cost basis / realised PnL survive trimming,
# and into a persisted per-(mint, slot, side) attribution aggregate (see
# simulator_slot_attribution) so their source slot survives for the copy
# runner's E4 eligible-SELL-base calculation.
# Terminal non-filled orders (REJECTED / CANCELLED) are pure history too and
# are capped at the same limit; live CREATED orders (including ones waiting
# for market data) are working state and are never evicted.
MAX_HISTORY_ENTRIES = 100

# Bound on the slot-attribution aggregate above: at most this many
# (slot, side) rows per mint. Without a bound, one row per distinct
# evicted source slot grows forever on a long run even though history
# itself is capped. 1024 rows is ~10x the retained-history cap, so the
# exact (uncompacted) window covers far more distinct source slots than
# can be in flight as retained fills / pending orders in practice.
# Beyond it, the oldest rows are compacted into one prefix bucket per
# side (see PaperSimulator._compact_slot_attribution for the exactness /
# conservativeness argument). Must be >= 2 (one bucket per side).
MAX_SLOT_ATTRIBUTION_ROWS_PER_MINT = 1024

TERMINAL_ORDER_STATUSES = frozenset({"REJECTED", "CANCELLED"})

# Reservations (audit 03 E5): a live (CREATED) order encumbers funds from
# the moment it is created, so two orders queued in one scan cannot both be
# sized/spent against the same balance:
#   * BUY  — reserves its target_notional_usd in the quote mint (a BUY
#     without a USD target has no knowable quote cost at create time and
#     reserves nothing; it is still balance-checked at fill time);
#   * SELL — reserves its resolved quantity in the asset mint. For a
#     wallet-copy SELL (source_sell_fraction set) the quantity is only
#     resolved when the runner pins the eligible base (E4: details
#     eligible_quantity / pinned_base_quantity), so it reserves nothing
#     until pinned, then reserves fraction x pinned base.
# Only CREATED orders count toward reserved/available balances. The
# reservation ROW is kept after the order turns terminal (FILLED /
# REJECTED / CANCELLED, or is evicted by the history cap) as evidence —
# mirroring Rust PR #66 — but is excluded from totals from that moment.
# A fill may spend its OWN reservation, never an earlier order's:
# fill-time availability is first-come-first-served (an order is blocked
# only by encumbrances older than itself, so over-subscribed orders
# cannot deadlock each other). Both the in-memory check in execute_order
# and the DB-authoritative check in _persist (fresh balances inside
# BEGIN IMMEDIATE) enforce that.


class PaperSimulator:
    """Persist simulated orders/fills; never broadcasts or signs transactions."""

    def __init__(self, initial_balances=None, db_path=None, max_history_entries=MAX_HISTORY_ENTRIES):
        if (not isinstance(max_history_entries, int) or isinstance(max_history_entries, bool)
                or max_history_entries < 1):
            raise ValueError("max_history_entries must be a positive integer.")
        self.max_history_entries = max_history_entries
        self.db_path = Path(db_path) if db_path is not None else None
        self.balances = {}
        for mint, amount in (initial_balances or {}).items():
            if not isinstance(mint, str) or not mint.strip():
                raise ValueError("Balance token mint is required.")
            self.balances[mint] = decimal_value(amount, "Initial balance", allow_zero=True)
        self.orders = {}
        self.fills = []
        self.processed_signals = set()
        # PnL state folded from fills evicted by the history cap:
        # mint -> {quantity, cost_basis (None when basis incomplete),
        # basis_complete, realized_pnl, realized_complete, realized_events}
        self._pnl_checkpoint = {}
        # Source-slot attribution folded from fills evicted by the history
        # cap: (mint, slot, side) -> Decimal quantity. Persisted in
        # simulator_slot_attribution so the copy runner's E4 eligible-SELL
        # base keeps an evicted fill's true source slot instead of letting
        # it collapse into the unattributed opening position.
        self._slot_attribution = {}
        # signal_ids whose orders were deleted by the history cap; kept so
        # deduplication survives eviction (mirrors the processed-signatures
        # pattern used elsewhere in the engine).
        self._evicted_signal_ids = set()
        # Materialised reservation rows (evidence, incl. terminal orders):
        # order_id -> {"mint": str, "amount": Decimal}. Live totals are
        # always derived from CREATED orders, never from this dict alone.
        self._reservations = {}
        self._initial_balance_value = None
        self._initial_balance_mint = None
        self._rebuild_pnl_ledger()
        if self.db_path:
            self._initialize()
            self._initial_balance_value = self._stored_initial_balance()
            if self._initial_balance_value is not None:
                self._initial_balance_mint = "USD"

    def _connect(self):
        return sqlite3.connect(str(self.db_path))

    def _initialize(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            with db:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("""CREATE TABLE IF NOT EXISTS simulator_meta(
                    key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS simulator_balances(
                    mint TEXT PRIMARY KEY, amount TEXT NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS simulated_orders(
                    order_id TEXT PRIMARY KEY, signal_id TEXT NOT NULL UNIQUE,
                    side TEXT NOT NULL, asset_mint TEXT NOT NULL, quantity TEXT NOT NULL,
                    quote_mint TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
                    created_at TEXT NOT NULL, details_json TEXT NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS simulated_fills(
                    fill_id TEXT PRIMARY KEY, order_id TEXT NOT NULL UNIQUE REFERENCES simulated_orders(order_id),
                    asset_mint TEXT NOT NULL, quantity TEXT NOT NULL, reference_price TEXT NOT NULL,
                    execution_price TEXT NOT NULL, gross_quote TEXT NOT NULL, fee TEXT NOT NULL,
                    network_cost TEXT NOT NULL, net_quote TEXT NOT NULL, currency TEXT NOT NULL,
                    price_source TEXT NOT NULL, price_timestamp TEXT NOT NULL,
                    price_age_seconds INTEGER NOT NULL, slippage_bps INTEGER NOT NULL,
                    created_at TEXT NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS simulator_pnl_checkpoint(
                    mint TEXT PRIMARY KEY, quantity TEXT NOT NULL, cost_basis TEXT,
                    basis_complete INTEGER NOT NULL, realized_pnl TEXT NOT NULL,
                    realized_complete INTEGER NOT NULL, realized_events INTEGER NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS simulator_evicted_signals(
                    signal_id TEXT PRIMARY KEY)""")
                db.execute("""CREATE TABLE IF NOT EXISTS simulator_slot_attribution(
                    mint TEXT NOT NULL, slot INTEGER NOT NULL, side TEXT NOT NULL,
                    quantity TEXT NOT NULL, PRIMARY KEY(mint, slot, side))""")
                db.execute("""CREATE TABLE IF NOT EXISTS simulator_reservations(
                    order_id TEXT PRIMARY KEY, mint TEXT NOT NULL, amount TEXT NOT NULL)""")
                initialized = db.execute("SELECT value FROM simulator_meta WHERE key='initialized'").fetchone()
                if initialized is None:
                    db.executemany("INSERT INTO simulator_balances VALUES(?,?)",
                                   [(m, str(a)) for m, a in self.balances.items()])
                    db.execute("INSERT INTO simulator_meta VALUES('initialized','1')")
                else:
                    self.balances = {m: Decimal(a) for m, a in
                                     db.execute("SELECT mint,amount FROM simulator_balances")}
                for row in db.execute("SELECT order_id,signal_id,side,asset_mint,quantity,quote_mint,status,reason,created_at,details_json FROM simulated_orders ORDER BY rowid"):
                    self.orders[row[0]] = {
                        "order_id": row[0], "signal_id": row[1], "side": row[2],
                        "asset_mint": row[3], "quantity": row[4], "quote_mint": row[5],
                        "status": row[6], "reason": row[7], "created_at": row[8],
                        "details": json.loads(row[9]),
                    }
                self._pnl_checkpoint = {
                    row[0]: {"quantity": Decimal(row[1]),
                             "cost_basis": None if row[2] is None else Decimal(row[2]),
                             "basis_complete": bool(row[3]),
                             "realized_pnl": Decimal(row[4]),
                             "realized_complete": bool(row[5]),
                             "realized_events": int(row[6])}
                    for row in db.execute("""SELECT mint,quantity,cost_basis,basis_complete,
                        realized_pnl,realized_complete,realized_events
                        FROM simulator_pnl_checkpoint""")}
                self._evicted_signal_ids = {row[0] for row in
                    db.execute("SELECT signal_id FROM simulator_evicted_signals")}
                self._slot_attribution = {
                    (row[0], int(row[1]), row[2]): Decimal(row[3])
                    for row in db.execute(
                        "SELECT mint,slot,side,quantity FROM simulator_slot_attribution")}
                # Migration: a database written before the attribution
                # bound existed may hold more rows per mint than the cap;
                # compact on load and persist in this same transaction.
                compacted_mints = self._compact_slot_attribution(
                    self._slot_attribution)
                if compacted_mints:
                    self._store_slot_attribution(db, compacted_mints)
                self._reservations = {
                    row[0]: {"mint": row[1], "amount": Decimal(row[2])}
                    for row in db.execute(
                        "SELECT order_id,mint,amount FROM simulator_reservations")}
                # Backfill: databases written before reservations existed
                # have live orders but no reservation rows. The spec is a
                # pure function of the order, so rebuild the rows exactly.
                for loaded_order in self.orders.values():
                    loaded_spec = self._reservation_for_order(loaded_order)
                    if loaded_spec is not None:
                        db.execute("""INSERT INTO simulator_reservations VALUES(?,?,?)
                            ON CONFLICT(order_id) DO UPDATE SET mint=excluded.mint,
                            amount=excluded.amount""",
                            (loaded_order["order_id"], loaded_spec[0], str(loaded_spec[1])))
                        self._reservations[loaded_order["order_id"]] = {
                            "mint": loaded_spec[0], "amount": loaded_spec[1]}
                # Per the signal-consumption policy above, REJECTED/CANCELLED
                # orders do not consume their signal: it stays retryable
                # (reactivatable via create_order) after a reopen. Evicted
                # FILLED signals (in _evicted_signal_ids) stay duplicates.
                self.processed_signals = {
                    o["signal_id"] for o in self.orders.values()
                    if o["status"] not in _RETRYABLE_ORDER_STATUSES} | self._evicted_signal_ids
                fill_rows = db.execute("""SELECT f.fill_id,f.order_id,o.side,f.asset_mint,f.quantity,
                    o.quote_mint,f.reference_price,f.execution_price,f.gross_quote,f.fee,
                    f.network_cost,f.net_quote,f.currency,f.price_source,f.price_timestamp,
                    f.price_age_seconds,f.slippage_bps,f.created_at
                    FROM simulated_fills f JOIN simulated_orders o ON o.order_id=f.order_id
                    ORDER BY f.rowid""").fetchall()
                self.fills = [dict(zip(
                    ("fill_id","order_id","side","asset_mint","quantity","quote_mint",
                     "reference_price","execution_price","gross_quote","fee","network_cost",
                     "net_quote","currency","price_source","price_timestamp","price_age_seconds",
                     "slippage_bps","created_at"), row)) for row in fill_rows]
        # Startup trim: a database written before the cap existed (or reopened
        # with a smaller cap) is brought back within the limit, folding the
        # evicted fills into the PnL checkpoint rather than dropping them.
        excess = len(self.fills) - self.max_history_entries
        if excess > 0:
            with closing(self._connect()) as db:
                with db:
                    db.execute("PRAGMA foreign_keys=ON")
                    self._evict_fills(self.fills[:excess], db)
        # Startup trim for terminal orders: a legacy database (written
        # before terminal orders were capped, or reopened with a smaller
        # cap) may hold more REJECTED/CANCELLED history than the limit.
        terminal_count = sum(1 for o in self.orders.values()
                             if o["status"] in TERMINAL_ORDER_STATUSES)
        if terminal_count > self.max_history_entries:
            with closing(self._connect()) as db:
                with db:
                    db.execute("PRAGMA foreign_keys=ON")
                    self._trim_terminal_orders(db)
        self._rebuild_pnl_ledger()

    def _refresh_from_db(self):
        """Reload balances/orders/fills from the DB (the authoritative state).

        Used after a cross-instance conflict is detected so this instance's
        in-memory state ends up consistent with what is actually persisted.
        """
        if self.db_path is None:
            return
        with closing(self._connect()) as db:
            balances = {m: Decimal(a) for m, a in
                        db.execute("SELECT mint,amount FROM simulator_balances")}
            orders = {}
            for row in db.execute("SELECT order_id,signal_id,side,asset_mint,quantity,quote_mint,status,reason,created_at,details_json FROM simulated_orders"):
                orders[row[0]] = {
                    "order_id": row[0], "signal_id": row[1], "side": row[2],
                    "asset_mint": row[3], "quantity": row[4], "quote_mint": row[5],
                    "status": row[6], "reason": row[7], "created_at": row[8],
                    "details": json.loads(row[9]),
                }
            fill_rows = db.execute("""SELECT f.fill_id,f.order_id,o.side,f.asset_mint,f.quantity,
                o.quote_mint,f.reference_price,f.execution_price,f.gross_quote,f.fee,
                f.network_cost,f.net_quote,f.currency,f.price_source,f.price_timestamp,
                f.price_age_seconds,f.slippage_bps,f.created_at
                FROM simulated_fills f JOIN simulated_orders o ON o.order_id=f.order_id
                ORDER BY f.rowid""").fetchall()
            fills = [dict(zip(
                ("fill_id","order_id","side","asset_mint","quantity","quote_mint",
                 "reference_price","execution_price","gross_quote","fee","network_cost",
                 "net_quote","currency","price_source","price_timestamp","price_age_seconds",
                 "slippage_bps","created_at"), row)) for row in fill_rows]
            # Integration (idempotency + history-cap): the PnL checkpoint
            # and evicted-signal set are persisted state too — a refresh
            # that dropped them would corrupt capped-history PnL and let
            # evicted FILLED signals be resubmitted as new.
            pnl_checkpoint = {
                row[0]: {"quantity": Decimal(row[1]),
                         "cost_basis": None if row[2] is None else Decimal(row[2]),
                         "basis_complete": bool(row[3]),
                         "realized_pnl": Decimal(row[4]),
                         "realized_complete": bool(row[5]),
                         "realized_events": int(row[6])}
                for row in db.execute("""SELECT mint,quantity,cost_basis,basis_complete,
                    realized_pnl,realized_complete,realized_events
                    FROM simulator_pnl_checkpoint""")}
            evicted_signal_ids = {row[0] for row in
                db.execute("SELECT signal_id FROM simulator_evicted_signals")}
            slot_attribution = {
                (row[0], int(row[1]), row[2]): Decimal(row[3])
                for row in db.execute(
                    "SELECT mint,slot,side,quantity FROM simulator_slot_attribution")}
            # Bound in memory even if another (older) instance persisted
            # more rows than the cap; the compacted rows reach the DB on
            # the next eviction store for that mint or on reopen. This
            # is a read path, so it does not write here.
            self._compact_slot_attribution(slot_attribution)
            reservations = {
                row[0]: {"mint": row[1], "amount": Decimal(row[2])}
                for row in db.execute(
                    "SELECT order_id,mint,amount FROM simulator_reservations")}
        self.balances = balances
        self.orders = orders
        self.fills = fills
        self._pnl_checkpoint = pnl_checkpoint
        self._evicted_signal_ids = evicted_signal_ids
        self._slot_attribution = slot_attribution
        self._reservations = reservations
        self.processed_signals = {
            o["signal_id"] for o in orders.values()
            if o["status"] not in _RETRYABLE_ORDER_STATUSES} | evicted_signal_ids
        # Keep the initial-balance bookkeeping in sync with the DB too:
        # a stale instance must not act on an initial balance another
        # instance has since persisted.
        stored_initial_balance = self._stored_initial_balance()
        if stored_initial_balance is not None:
            self._initial_balance_value = stored_initial_balance
            if self._initial_balance_mint is None:
                self._initial_balance_mint = "USD"
        self._rebuild_pnl_ledger()

    @staticmethod
    def _reservation_for_order(order):
        """Return (mint, Decimal amount) this order reserves, or None.

        See the E5 note at TERMINAL_ORDER_STATUSES. Pure function of the
        order dict, so the in-memory totals, the persisted reservation
        table and the in-transaction DB check can never disagree about
        what an order encumbers.
        """
        details = order.get("details") or {}
        try:
            if order.get("side") == "BUY":
                target = details.get("target_notional_usd")
                if target is None:
                    return None
                mint, amount = order.get("quote_mint"), Decimal(str(target))
            elif order.get("side") == "SELL":
                mint = order.get("asset_mint")
                fraction = details.get("source_sell_fraction")
                if fraction is not None:
                    base = details.get("pinned_base_quantity")
                    if base is None:
                        base = details.get("eligible_quantity")
                    if base is None:
                        return None  # copy SELL not pinned yet (E4)
                    amount = exact_decimal_multiply(Decimal(str(base)), Decimal(str(fraction)))
                else:
                    amount = Decimal(str(order.get("quantity")))
            else:
                return None
        except Exception:
            return None
        if not mint or not amount.is_finite() or amount <= 0:
            return None
        return (mint, amount)

    def reserved_balance(self, mint, *, exclude_order_id=None):
        """Funds of `mint` encumbered by live (CREATED) orders right now."""
        total = Decimal("0")
        for order in self.orders.values():
            if order["status"] != "CREATED" or order["order_id"] == exclude_order_id:
                continue
            spec = self._reservation_for_order(order)
            if spec is not None and spec[0] == mint:
                total = exact_decimal_add(total, spec[1])
        return total

    def available_balance(self, mint, *, exclude_order_id=None):
        """Balance of `mint` not encumbered by other live orders.

        With ``exclude_order_id``, that order's own reservation is treated
        as available to itself (a fill spends its own encumbrance).
        """
        return exact_decimal_subtract(
            self.balances.get(mint, Decimal("0")),
            self.reserved_balance(mint, exclude_order_id=exclude_order_id))

    def _reserved_before(self, mint, order_id):
        """Reservations of live orders created BEFORE `order_id`.

        Fill-time availability is first-come-first-served: an order is
        blocked only by encumbrances older than itself, never by later
        orders (otherwise two over-subscribed orders could deadlock each
        other with neither able to fill). Orders are iterated in
        insertion (rowid) order; an unknown order_id falls back to all
        other live orders' reservations.
        """
        total = Decimal("0")
        for order in self.orders.values():
            if order["order_id"] == order_id:
                return total
            if order["status"] != "CREATED":
                continue
            spec = self._reservation_for_order(order)
            if spec is not None and spec[0] == mint:
                total = exact_decimal_add(total, spec[1])
        return self.reserved_balance(mint, exclude_order_id=order_id)

    def reservations(self):
        """All persisted reservation rows (live and terminal evidence)."""
        result = []
        for order_id, entry in self._reservations.items():
            order = self.orders.get(order_id)
            result.append({
                "order_id": order_id, "mint": entry["mint"],
                "amount": str(entry["amount"]),
                "active": bool(order is not None and order["status"] == "CREATED"),
            })
        return result

    def _sync_reservation(self, order):
        spec = self._reservation_for_order(order)
        if spec is None:
            self._reservations.pop(order["order_id"], None)
        else:
            self._reservations[order["order_id"]] = {"mint": spec[0], "amount": spec[1]}

    @staticmethod
    def _db_reserved_before(db, order_id):
        """Per-mint reservation totals of CREATED orders persisted BEFORE
        `order_id` (by rowid) — the in-transaction counterpart of
        _reserved_before, computed from persisted rows so a stale
        instance cannot spend an earlier instance's encumbrance."""
        target = db.execute(
            "SELECT rowid FROM simulated_orders WHERE order_id=?",
            (order_id,)).fetchone()
        target_rowid = target[0] if target is not None else None
        totals = {}
        for row in db.execute(
                """SELECT rowid,order_id,side,asset_mint,quantity,quote_mint,details_json
                FROM simulated_orders WHERE status='CREATED' AND order_id != ?""",
                (order_id,)):
            if target_rowid is not None and row[0] > target_rowid:
                continue
            spec = PaperSimulator._reservation_for_order({
                "order_id": row[1], "side": row[2], "asset_mint": row[3],
                "quantity": row[4], "quote_mint": row[5],
                "details": json.loads(row[6])})
            if spec is not None:
                totals[spec[0]] = exact_decimal_add(totals.get(spec[0], Decimal("0")), spec[1])
        return totals

    def _persist(self, order, balances=None, fill=None, balance_deltas=None,
                 check_signal=False, allow_reactivation=False):
        """Persist one order (and optionally balances/a fill) atomically.

        The write runs inside a single BEGIN IMMEDIATE transaction so the
        database — not this instance's possibly stale in-memory snapshot —
        is authoritative (D1, the crash-recovery overlap case where two
        PaperSimulator instances share one db_path):

        * with ``check_signal`` (create_order), an existing row for the
          signal_id is classified inside the transaction: a live/filled
          order raises _DuplicateSignalError and a REJECTED/CANCELLED one
          raises _ReactivatableSignalError, instead of the raw
          sqlite3.IntegrityError the UNIQUE(signal_id) constraint produced;
        * an order whose persisted status is terminal (FILLED, CANCELLED
          or REJECTED) is authoritative: any further persist of it raises
          _OrderTerminalStateError (_OrderAlreadyFilledError for FILLED)
          and writes nothing — no status overwrite, no fill, no balance
          delta. The single exception is the sanctioned reactivation:
          with ``allow_reactivation`` (create_order only), a persisted
          REJECTED/CANCELLED row may transition back to CREATED. FILLED
          is never reactivatable;
        * with ``balance_deltas`` (a fill), the fill's per-mint deltas are
          applied to balances freshly read inside the transaction rather
          than overwriting the DB with this instance's in-memory dict, so
          a stale instance can no longer silently erase another instance's
          fill effects. The resulting authoritative balances are returned.
        """
        if self.db_path is None:
            self._sync_reservation(order)
            return None
        fresh_balances = None
        with closing(self._connect()) as db:
            db.isolation_level = None
            db.execute("BEGIN IMMEDIATE")
            try:
                if check_signal:
                    row = db.execute(
                        "SELECT order_id,status FROM simulated_orders WHERE signal_id=?",
                        (order["signal_id"],)).fetchone()
                    if row is not None and row[0] != order["order_id"]:
                        if row[1] in _RETRYABLE_ORDER_STATUSES:
                            raise _ReactivatableSignalError(row[0])
                        raise _DuplicateSignalError(order["signal_id"])
                current = db.execute(
                    "SELECT status FROM simulated_orders WHERE order_id=?",
                    (order["order_id"],)).fetchone()
                if current is not None and current[0] in _TERMINAL_ORDER_STATUSES:
                    persisted_status = current[0]
                    sanctioned_reactivation = (
                        allow_reactivation
                        and persisted_status in _RETRYABLE_ORDER_STATUSES
                        and order["status"] == "CREATED")
                    if not sanctioned_reactivation:
                        if persisted_status == "FILLED":
                            raise _OrderAlreadyFilledError(order["order_id"])
                        raise _OrderTerminalStateError(
                            order["order_id"], persisted_status)
                if balance_deltas is not None:
                    fresh_balances = {m: Decimal(a) for m, a in
                                        db.execute("SELECT mint,amount FROM simulator_balances")}
                    # E5, DB-authoritative: a fill may spend its own
                    # order's reservation but never an EARLIER live
                    # order's (first-come-first-served, matching
                    # _reserved_before). Spendable = persisted balance
                    # - reservations of CREATED orders persisted before
                    # this one.
                    reserved_before = self._db_reserved_before(db, order["order_id"])
                    for mint, delta in balance_deltas.items():
                        if delta < 0:
                            spendable = exact_decimal_subtract(
                                fresh_balances.get(mint, Decimal("0")),
                                reserved_before.get(mint, Decimal("0")))
                            if exact_decimal_negate(delta) > spendable:
                                raise _InsufficientPersistedBalanceError(mint)
                        updated_amount = exact_decimal_add(fresh_balances.get(mint, Decimal("0")), delta)
                        if updated_amount < 0:
                            raise _InsufficientPersistedBalanceError(mint)
                        fresh_balances[mint] = updated_amount
                    balances = fresh_balances
                db.execute("""INSERT INTO simulated_orders VALUES(?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(order_id) DO UPDATE SET signal_id=excluded.signal_id,
                    side=excluded.side,asset_mint=excluded.asset_mint,
                    quantity=excluded.quantity,quote_mint=excluded.quote_mint,
                    status=excluded.status,reason=excluded.reason,
                    created_at=excluded.created_at,details_json=excluded.details_json""",
                    (order["order_id"],order["signal_id"],order["side"],order["asset_mint"],
                     order["quantity"],order["quote_mint"],order["status"],order.get("reason"),
                     order["created_at"],json.dumps(order.get("details",{}),sort_keys=True)))
                # E5: materialise this order's reservation in the same
                # transaction. The row is evidence and is NOT deleted when
                # the order turns terminal — counting (reserved_balance /
                # _db_reserved_before) only ever joins CREATED orders.
                reservation_spec = self._reservation_for_order(order)
                if reservation_spec is None:
                    db.execute("DELETE FROM simulator_reservations WHERE order_id=?",
                               (order["order_id"],))
                else:
                    db.execute("""INSERT INTO simulator_reservations VALUES(?,?,?)
                        ON CONFLICT(order_id) DO UPDATE SET mint=excluded.mint,
                        amount=excluded.amount""",
                        (order["order_id"], reservation_spec[0], str(reservation_spec[1])))
                if balances is not None:
                    db.executemany("""INSERT INTO simulator_balances VALUES(?,?)
                    ON CONFLICT(mint) DO UPDATE SET amount=excluded.amount""",
                    [(m,str(a)) for m,a in balances.items()])
                if fill is not None:
                    db.execute("""INSERT INTO simulated_fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        tuple(fill[k] for k in ("fill_id","order_id","asset_mint","quantity","reference_price",
                        "execution_price","gross_quote","fee","network_cost","net_quote","currency",
                        "price_source","price_timestamp","price_age_seconds","slippage_bps","created_at")))
                    # Enforce the demo-history cap in the same transaction as
                    # the fill insert: evict the oldest fills beyond the cap.
                    total = db.execute("SELECT COUNT(*) FROM simulated_fills").fetchone()[0]
                    excess = total - self.max_history_entries
                    if excess > 0:
                        rows = db.execute("""SELECT f.fill_id,f.order_id,o.side,f.asset_mint,
                            f.quantity,o.quote_mint,f.reference_price,f.execution_price,
                            f.gross_quote,f.fee,f.network_cost,f.net_quote,f.currency,
                            f.price_source,f.price_timestamp,f.price_age_seconds,
                            f.slippage_bps,f.created_at,o.signal_id,o.details_json
                            FROM simulated_fills f JOIN simulated_orders o ON o.order_id=f.order_id
                            ORDER BY f.rowid LIMIT ?""", (excess,)).fetchall()
                        evicted = [dict(zip(
                            ("fill_id","order_id","side","asset_mint","quantity","quote_mint",
                             "reference_price","execution_price","gross_quote","fee","network_cost",
                             "net_quote","currency","price_source","price_timestamp","price_age_seconds",
                             "slippage_bps","created_at","signal_id","details_json"), row)) for row in rows]
                        for entry in evicted:
                            # Carry the evicted order's details (source
                            # slot) so _evict_fills can preserve its slot
                            # attribution even when this instance does not
                            # hold the order in memory.
                            try:
                                entry["details"] = json.loads(entry.pop("details_json"))
                            except Exception:
                                entry.pop("details_json", None)
                        self._evict_fills(evicted, db)
                # Enforce the same history cap on terminal (REJECTED /
                # CANCELLED) orders in the same transaction: this runs on
                # terminal transitions and on fill commits alike, so a
                # stream of rejected orders cannot grow history without
                # bound. Live CREATED orders are never touched.
                self._trim_terminal_orders(db)
                db.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                db.execute("ROLLBACK")
                # Belt-and-braces: never leak a raw UNIQUE(signal_id) /
                # UNIQUE(order_id fill) failure to callers.
                if fill is not None:
                    raise _OrderAlreadyFilledError(order["order_id"]) from exc
                if check_signal:
                    raise _DuplicateSignalError(order["signal_id"]) from exc
                raise
            except BaseException:
                db.execute("ROLLBACK")
                raise
        # Keep this instance's in-memory copy of the order in sync with
        # what was just persisted, even when the caller passed a stale
        # dict object (e.g. the copy runner holding references across a
        # DB refresh): without this, a later execute_order on the
        # in-memory dict would act on pre-persist field values.
        current_order = self.orders.get(order["order_id"])
        if current_order is not None and current_order is not order:
            current_order.update(order)
        self._sync_reservation(order)
        return fresh_balances

    @staticmethod
    def _empty_checkpoint_entry():
        return {"quantity": Decimal("0"), "cost_basis": Decimal("0"), "basis_complete": True,
                "realized_pnl": Decimal("0"), "realized_complete": True, "realized_events": 0}

    def _seed_pnl_ledger(self, ledger):
        """Seed a ledger with the checkpointed (evicted) position state.

        Positions are assigned directly instead of via deposit(unit_price=
        cost_basis/quantity): the division/multiplication round-trip through
        the 28-digit Decimal context can leave dust (e.g. basis 10 over qty 3
        seeds 9.999...9), which would corrupt later realised-PnL figures.
        Direct assignment reproduces the evicted state exactly. For an
        incomplete-basis position the stored cost_basis is irrelevant — the
        ledger never allocates from it while basis_complete is False and
        zeroes it when the position closes — so only the incompleteness flag
        and quantity are carried, preserving unknown basis honestly.
        """
        for mint, entry in self._pnl_checkpoint.items():
            if entry["quantity"] <= 0:
                continue
            pos = ledger._position(mint)
            pos["quantity"] = entry["quantity"]
            pos["cost_basis"] = entry["cost_basis"] if entry["basis_complete"] else Decimal("0")
            pos["basis_complete"] = entry["basis_complete"]

    @staticmethod
    def _replay_fills(ledger, fills):
        """Replay fills through a ledger (shared by rebuild and eviction fold)."""
        events = []
        for fill in fills:
            mint = fill["asset_mint"]
            quantity = fill["quantity"]
            price = fill["execution_price"]
            fee = fill["fee"]
            network = fill["network_cost"]
            if fill["side"] == "BUY":
                event = ledger.buy(mint, quantity, price, fee=fee, network_fee=network,
                                   timestamp=fill["created_at"])
            else:
                position = ledger.snapshot(mint)
                tracked = Decimal(position["quantity"])
                sold = Decimal(quantity)
                if sold > tracked:
                    # Initial virtual assets can lack acquisition history. Mark
                    # that missing basis unknown rather than assuming zero cost.
                    ledger.deposit(mint, exact_decimal_subtract(sold, tracked), unit_price=None,
                                   timestamp=fill["created_at"])
                event = ledger.sell(mint, quantity, price, fee=fee, network_fee=network,
                                    timestamp=fill["created_at"])
            events.append(event)
        return events

    def _fold_fills_into_checkpoint(self, evicted):
        """Fold evicted fills' net ledger effect into the PnL checkpoint."""
        if not evicted:
            return
        from engine.pnl import AverageCostLedger
        ledger = AverageCostLedger()
        self._seed_pnl_ledger(ledger)
        events = self._replay_fills(ledger, evicted)
        for event in events:
            if event["type"] != "SELL":
                continue
            entry = self._pnl_checkpoint.setdefault(event["mint"], self._empty_checkpoint_entry())
            entry["realized_events"] += 1
            if event["realized_pnl"] is None:
                # An evicted SELL with unknown basis poisons the mint's
                # cumulative realised PnL permanently: it stays unknown.
                entry["realized_complete"] = False
            else:
                entry["realized_pnl"] = exact_decimal_add(
                    entry["realized_pnl"], Decimal(event["realized_pnl"]))
        for mint, pos in ledger.positions.items():
            entry = self._pnl_checkpoint.setdefault(mint, self._empty_checkpoint_entry())
            entry["quantity"] = pos["quantity"]
            entry["basis_complete"] = pos["basis_complete"]
            entry["cost_basis"] = pos["cost_basis"] if pos["basis_complete"] else None

    def _store_checkpoint(self, db):
        db.execute("DELETE FROM simulator_pnl_checkpoint")
        db.executemany("INSERT INTO simulator_pnl_checkpoint VALUES(?,?,?,?,?,?,?)",
            [(mint, str(e["quantity"]),
              None if e["cost_basis"] is None else str(e["cost_basis"]),
              1 if e["basis_complete"] else 0, str(e["realized_pnl"]),
              1 if e["realized_complete"] else 0, e["realized_events"])
             for mint, e in sorted(self._pnl_checkpoint.items())])

    @staticmethod
    def _exact_decimal_sum(values):
        """Sum Decimals exactly, beyond the default 28-digit context.

        Attribution quantities can carry many significant digits; a plain
        ``sum`` would round a bucket total (and could even overstate a
        prior net by that rounding), breaking exact conservation.
        """
        values = list(values)
        if not any(value != 0 for value in values):
            return Decimal("0")
        return exact_decimal_sum(values)

    @staticmethod
    def _compact_slot_attribution(attribution, mints=None):
        """Bound ``attribution`` to MAX_SLOT_ATTRIBUTION_ROWS_PER_MINT rows
        per mint, in place; return the set of mints that changed.

        Why this compaction is safe. The only consumer,
        paper_copy_runner._eligible_sell_base, uses the aggregate for a
        SELL at source slot S through exactly two numbers per mint: the
        total net (BUY - SELL over all slots, which fixes the opening /
        unattributed bucket) and the prior net (BUY - SELL over slots
        strictly before S); eligible = opening + prior net, clamped to
        [0, balance]. So a compaction must preserve the total exactly
        and must never overstate the prior net for any S (overstating it
        is precisely the W7 leak: a later-slot BUY enlarging an earlier
        SELL's base).

        When a mint exceeds the cap, its oldest rows (by slot) are merged
        into at most two prefix buckets, using real merged slots so the
        on-disk schema and old readers are unaffected (no sentinel):
          * merged BUYs  -> one BUY row at the MAXIMUM merged BUY slot:
            counted as prior only for S beyond every merged BUY slot, so
            counted prior BUY <= exact prior BUY for every S;
          * merged SELLs -> one SELL row at the MINIMUM merged SELL slot:
            counted as prior whenever any merged SELL is prior, so
            counted prior SELL >= exact prior SELL for every S.
        Hence compacted prior net <= exact prior net for every S, the
        per-side totals (and so the total net / opening bucket) are
        conserved Decimal-exactly, and compaction can never enlarge a
        SELL's eligible base. It is EXACT for any S greater than every
        compacted slot — the realistic future case, since source slots
        are monotonic and only the oldest slots are compacted, leaving
        the newest ~cap slots exact — and exact for S at/before the
        oldest compacted slot. The one tradeoff: a very-late SELL whose
        slot falls strictly inside the compacted prefix range may get a
        smaller (conservative, under-selling) pinned base than the
        uncompacted aggregate would give. Re-compacting buckets with
        newer rows preserves the argument (a BUY bucket only moves to a
        later slot, a SELL bucket keeps its earliest slot), as does a
        late-evicted old-slot fill landing beside existing buckets.
        Zero-quantity rows/buckets contribute nothing to either number
        and are dropped. The bound is per mint; distinct mints are
        bounded by the mints actually traded, like the PnL checkpoint.
        """
        cap = MAX_SLOT_ATTRIBUTION_ROWS_PER_MINT
        rows_by_mint = {}
        for (mint, slot, side), quantity in attribution.items():
            if mints is None or mint in mints:
                rows_by_mint.setdefault(mint, []).append((slot, side, quantity))
        changed = set()
        for mint, rows in rows_by_mint.items():
            nonzero = [row for row in rows if row[2] != 0]
            if len(nonzero) <= cap:
                if len(nonzero) != len(rows):
                    for slot, side, _quantity in rows:
                        del attribution[(mint, slot, side)]
                    for slot, side, quantity in nonzero:
                        attribution[(mint, slot, side)] = quantity
                    changed.add(mint)
                continue
            # Merge enough of the oldest rows that replacing them with at
            # most two buckets (one per side) brings the mint to the cap.
            merge_count = min(len(nonzero), len(nonzero) - cap + 2)
            sorted_rows = sorted(nonzero, key=lambda row: (row[0], row[1]))
            oldest, kept = sorted_rows[:merge_count], sorted_rows[merge_count:]
            buy_rows = [row for row in oldest if row[1] == "BUY"]
            sell_rows = [row for row in oldest if row[1] == "SELL"]
            other_rows = [row for row in oldest
                          if row[1] not in ("BUY", "SELL")]
            for slot, side, _quantity in rows:
                del attribution[(mint, slot, side)]
            for slot, side, quantity in kept:
                attribution[(mint, slot, side)] = quantity
            # Rows with an unrecognised side are ignored by the consumer;
            # keep them exact rather than folding them into a bucket.
            for slot, side, quantity in other_rows:
                key = (mint, slot, side)
                attribution[key] = PaperSimulator._exact_decimal_sum(
                    [attribution.get(key, Decimal("0")), quantity])
            if buy_rows:
                bucket_quantity = PaperSimulator._exact_decimal_sum(
                    row[2] for row in buy_rows)
                if bucket_quantity != 0:
                    key = (mint, max(row[0] for row in buy_rows), "BUY")
                    attribution[key] = PaperSimulator._exact_decimal_sum(
                        [attribution.get(key, Decimal("0")), bucket_quantity])
            if sell_rows:
                bucket_quantity = PaperSimulator._exact_decimal_sum(
                    row[2] for row in sell_rows)
                if bucket_quantity != 0:
                    key = (mint, min(row[0] for row in sell_rows), "SELL")
                    attribution[key] = PaperSimulator._exact_decimal_sum(
                        [attribution.get(key, Decimal("0")), bucket_quantity])
            changed.add(mint)
        return changed

    def _fold_fills_into_slot_attribution(self, evicted):
        """Preserve source-slot attribution for fills leaving the history cap.

        The copy runner's E4 eligible-SELL-base calculation attributes the
        live balance to source slots via retained fills. Eviction is FIFO
        by fill order, not slot order, so without this fold an evicted
        fill's quantity would collapse into the unattributed opening
        bucket — which is treated as predating every source slot — and a
        SELL could sell tokens whose source BUY actually came AFTER the
        SELL's slot. Folding each evicted fill into this (mint, slot,
        side) aggregate keeps its true slot. Fills with no source slot are
        not recorded: unattributed fills are treated as predating every
        SELL anyway, so the opening bucket is already correct for them.
        Returns the set of mints whose aggregate changed. Must run before
        the evicted orders are popped from self.orders (the in-memory
        fallback for resolving a fill's slot).
        """
        affected = set()
        for fill in evicted:
            details = fill.get("details")
            if details is None:
                order = self.orders.get(fill["order_id"]) or {}
                details = order.get("details") or {}
            slot = _source_slot_number(details.get("source_slot"))
            if slot is None:
                continue
            try:
                quantity = Decimal(str(fill["quantity"]))
            except Exception:
                continue
            key = (fill["asset_mint"], slot, fill["side"])
            self._slot_attribution[key] = self._exact_decimal_sum(
                [self._slot_attribution.get(key, Decimal("0")), quantity])
            affected.add(fill["asset_mint"])
        if affected:
            # Keep the aggregate bounded (see _compact_slot_attribution);
            # _evict_fills persists the compacted rows in the same
            # transaction as the eviction that triggered them.
            self._compact_slot_attribution(self._slot_attribution, affected)
        return affected

    def _store_slot_attribution(self, db, mints):
        """Persist the slot-attribution aggregate for the given mints."""
        for mint in mints:
            db.execute("DELETE FROM simulator_slot_attribution WHERE mint=?",
                       (mint,))
        db.executemany(
            "INSERT INTO simulator_slot_attribution VALUES(?,?,?,?)",
            [(mint, slot, side, str(quantity))
             for (mint, slot, side), quantity in sorted(
                 self._slot_attribution.items(), key=lambda item: item[0])
             if mint in mints])

    def slot_attribution(self, mint):
        """Evicted fills' source-slot attribution for ``mint``.

        Returns a list of (slot, side, quantity) triples aggregated from
        fills evicted by the demo-history cap, so callers (the copy
        runner's E4 eligible-base calculation) can attribute the live
        balance to source slots even after the fills themselves are gone.
        Quantities are Decimals; the aggregate is persisted and survives
        restart. Bounded per mint (MAX_SLOT_ATTRIBUTION_ROWS_PER_MINT):
        the oldest slots may be compacted into one prefix bucket per
        side, which preserves per-side totals exactly and never
        overstates the quantity attributable to slots before any given
        slot (see _compact_slot_attribution).
        """
        return [(slot, side, quantity)
                for (m, slot, side), quantity in self._slot_attribution.items()
                if m == mint]

    def _evict_fills(self, evicted, db=None):
        """Evict fills from history: fold them into the PnL checkpoint, drop
        their fill/order rows, and preserve their signal_ids for dedup.

        ``evicted`` entries must carry fill_id, order_id and signal_id.
        When ``db`` is given the storage changes happen in that transaction;
        in-memory state is updated either way.
        """
        if not evicted:
            return
        self._fold_fills_into_checkpoint(evicted)
        attribution_mints = self._fold_fills_into_slot_attribution(evicted)
        fill_ids = [f["fill_id"] for f in evicted]
        order_ids = [f["order_id"] for f in evicted]
        # Resolve signal_ids from the eviction rows (DB path) or from the
        # in-memory orders being removed (in-memory/startup paths).
        known_signals = {f["order_id"]: f.get("signal_id") for f in evicted}
        for order_id in order_ids:
            order = self.orders.pop(order_id, None)
            if order is not None:
                known_signals[order_id] = order["signal_id"]
        for signal_id in known_signals.values():
            if signal_id:
                self._evicted_signal_ids.add(signal_id)
                self.processed_signals.add(signal_id)
        evicted_fill_ids = set(fill_ids)
        self.fills = [f for f in self.fills if f["fill_id"] not in evicted_fill_ids]
        if db is not None:
            self._store_checkpoint(db)
            if attribution_mints:
                self._store_slot_attribution(db, attribution_mints)
            db.executemany("INSERT OR IGNORE INTO simulator_evicted_signals VALUES(?)",
                           [(s,) for s in known_signals.values() if s])
            db.executemany("DELETE FROM simulated_fills WHERE fill_id=?",
                           [(i,) for i in fill_ids])
            db.executemany("DELETE FROM simulated_orders WHERE order_id=?",
                           [(i,) for i in order_ids])

    def _evict_terminal_orders(self, evicted, db=None):
        """Evict terminal (REJECTED/CANCELLED) orders from history.

        Policy distinction from fill eviction: a FILLED order's signal must
        remain a permanent DUPLICATE, which is what
        simulator_evicted_signals is for — fills only (see _evict_fills).
        An evicted REJECTED/CANCELLED order's signal is therefore NOT added
        to simulator_evicted_signals and is dropped from processed_signals:
        once its history row is trimmed, resubmitting that signal may
        legitimately create a fresh order.
        """
        if not evicted:
            return
        order_ids = []
        for entry in evicted:
            order_id = entry["order_id"]
            order_ids.append(order_id)
            order = self.orders.pop(order_id, None)
            signal_id = entry.get("signal_id")
            if signal_id is None and order is not None:
                signal_id = order["signal_id"]
            if signal_id and signal_id not in self._evicted_signal_ids:
                self.processed_signals.discard(signal_id)
        if db is not None:
            db.executemany("DELETE FROM simulated_orders WHERE order_id=?",
                           [(i,) for i in order_ids])

    def _trim_terminal_orders(self, db=None):
        """Keep only the latest ``max_history_entries`` terminal orders.

        "Latest" is by insertion/rowid order, consistent with fill
        eviction. With ``db`` the candidates come from storage (authoritative
        inside _persist's transaction); without it they come from the
        in-memory orders (insertion-ordered dict).
        """
        if db is not None:
            rows = db.execute(
                """SELECT order_id, signal_id FROM simulated_orders
                WHERE status IN ('REJECTED','CANCELLED') ORDER BY rowid"""
            ).fetchall()
            excess = len(rows) - self.max_history_entries
            if excess <= 0:
                return
            evicted = [{"order_id": row[0], "signal_id": row[1]}
                       for row in rows[:excess]]
        else:
            terminal = [o for o in self.orders.values()
                        if o["status"] in TERMINAL_ORDER_STATUSES]
            excess = len(terminal) - self.max_history_entries
            if excess <= 0:
                return
            evicted = terminal[:excess]
        self._evict_terminal_orders(evicted, db=db)

    def create_order(self, signal_id, side, asset_mint, quantity, quote_mint, *, created_at, details=None):
        """Create a paper order for a signal, deduplicated by signal_id.

        Signal-consumption policy (see _RETRYABLE_ORDER_STATUSES): a
        CREATED or FILLED order consumes its signal_id (DUPLICATE). A
        terminal REJECTED or CANCELLED order does NOT consume it: calling
        create_order again with the same signal_id reactivates the same
        persisted row — same order_id — back to CREATED with the new
        quantity/details, after which execute_order can fill it exactly
        once. Duplicate detection is DB-authoritative: the check runs
        inside _persist's BEGIN IMMEDIATE transaction, so a stale second
        instance gets the normal DUPLICATE result (or a reactivation)
        instead of an sqlite3.IntegrityError.
        """
        if not isinstance(signal_id, str) or not signal_id.strip():
            raise ValueError("Signal ID is required for deduplication.")
        existing = next((o for o in self.orders.values()
                         if o["signal_id"] == signal_id), None)
        if existing is not None and existing["status"] not in _RETRYABLE_ORDER_STATUSES:
            return {"status": "DUPLICATE", "signal_id": signal_id}
        if existing is None and signal_id in self.processed_signals:
            return {"status": "DUPLICATE", "signal_id": signal_id}
        if side not in {"BUY", "SELL"}:
            raise ValueError("Side must be BUY or SELL.")
        if not isinstance(asset_mint,str) or not asset_mint or not isinstance(quote_mint,str) or not quote_mint or asset_mint == quote_mint:
            raise ValueError("Distinct asset and quote mints are required.")
        qty = decimal_value(quantity, "Order quantity")
        parse_timestamp(created_at)
        order = {"order_id": existing["order_id"] if existing is not None else str(uuid.uuid4()),
                 "signal_id": signal_id, "side": side,
                 "asset_mint": asset_mint, "quantity": str(qty), "quote_mint": quote_mint,
                 "status": "CREATED", "reason": None, "created_at": created_at, "details": {
                     "mode": "PAPER_SIMULATION", "real_trading": False, "transaction_broadcast": False,
                     **(details if isinstance(details, dict) else {})}}
        try:
            self._persist(order, check_signal=True, allow_reactivation=True)
        except _DuplicateSignalError:
            # Another instance persisted this signal first; sync from the
            # DB and return the normal duplicate result — never crash.
            self._refresh_from_db()
            return {"status": "DUPLICATE", "signal_id": signal_id}
        except _OrderTerminalStateError:
            self._refresh_from_db()
            return {"status": "DUPLICATE", "signal_id": signal_id}
        except _ReactivatableSignalError as reactivatable:
            # The persisted row for this signal is REJECTED/CANCELLED in
            # the DB but unknown to this (stale) instance: reactivate that
            # row instead of inserting a new one.
            order = dict(order, order_id=reactivatable.order_id)
            try:
                self._persist(order, check_signal=True, allow_reactivation=True)
            except (_DuplicateSignalError, _OrderTerminalStateError):
                self._refresh_from_db()
                return {"status": "DUPLICATE", "signal_id": signal_id}
        self.orders[order["order_id"]] = order
        self.processed_signals.add(signal_id)
        return dict(order)

    def set_initial_virtual_balance(self, amount, mint="USD"):
        """Set the starting paper balance exactly once before any simulated fills."""
        if not isinstance(mint, str) or not mint.strip() or len(mint.strip()) > 128:
            raise ValueError("A token mint or paper asset symbol (max 128 characters) is required.")
        mint = mint.strip()
        value = decimal_value(amount, "Initial virtual balance", allow_zero=True)
        stored_initial_balance = self._stored_initial_balance()
        if stored_initial_balance is None:
            stored_initial_balance = self._initial_balance_value
        if stored_initial_balance is not None:
            if Decimal(stored_initial_balance) != value or self._initial_balance_mint != mint:
                raise ValueError("Starting balance has already been set and cannot be changed.")
            if self.balances.get(mint) != value:
                raise ValueError("The stored starting balance does not match this asset balance.")
            return {"mint": mint, "initial_balance": str(value), "balance": str(value),
                    "simulated": True, "real_trading": False, "transaction_broadcast": False}
        if any(order.get("status") == "FILLED" for order in self.orders.values()):
            raise ValueError("Starting balance cannot be changed after a paper order has filled.")
        if self.db_path is not None:
            # The guard above scans this instance's possibly stale
            # in-memory orders, so re-check it against the DATABASE
            # inside the same BEGIN IMMEDIATE transaction that performs
            # the write: any persisted FILLED order or fill row — e.g.
            # one written by a fresher instance after this instance was
            # constructed — blocks the change, and the balance/meta
            # writes are atomic with that check.
            with closing(self._connect()) as db:
                db.isolation_level = None
                db.execute("BEGIN IMMEDIATE")
                try:
                    stored_row = db.execute(
                        "SELECT value FROM simulator_meta WHERE key='initial_balance'"
                    ).fetchone()
                    if stored_row is not None and Decimal(stored_row[0]) != value:
                        raise ValueError(
                            "Starting balance has already been set and cannot be changed.")
                    if stored_row is None:
                        filled_row = db.execute(
                            "SELECT 1 FROM simulated_orders WHERE status='FILLED' LIMIT 1"
                        ).fetchone()
                        fill_row = db.execute(
                            "SELECT 1 FROM simulated_fills LIMIT 1").fetchone()
                        if filled_row is not None or fill_row is not None:
                            raise ValueError(
                                "Starting balance cannot be changed after a paper order has filled.")
                        db.execute(
                            """INSERT INTO simulator_balances(mint, amount) VALUES(?, ?)
                            ON CONFLICT(mint) DO UPDATE SET amount=excluded.amount""",
                            (mint, str(value)),
                        )
                        db.execute(
                            """INSERT INTO simulator_meta(key, value) VALUES('initial_balance', ?)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                            (str(value),),
                        )
                    db.execute("COMMIT")
                except BaseException:
                    db.execute("ROLLBACK")
                    raise
        self.balances[mint] = value
        self._initial_balance_value = str(value)
        self._initial_balance_mint = mint
        return {"mint": mint, "initial_balance": str(value), "balance": str(value),
                "simulated": True, "real_trading": False, "transaction_broadcast": False}

    def set_virtual_balance(self, amount, mint="USD"):
        """Replace the current virtual cash balance; never touches real funds."""
        if not isinstance(mint, str) or not mint.strip() or len(mint.strip()) > 128:
            raise ValueError("A virtual balance currency is required.")
        mint = mint.strip()
        value = decimal_value(amount, "Virtual balance", allow_zero=True)
        if value < 0:
            raise ValueError("Virtual balance cannot be negative.")
        if self.db_path is not None:
            # The write runs inside a BEGIN IMMEDIATE transaction and the
            # instance is refreshed from the DB afterwards, so at least
            # the writing instance ends up consistent with the persisted
            # state (including any fills other instances wrote).
            # RESIDUAL RISK: the value is caller-supplied with explicit
            # absolute 'set' semantics, so a caller computing it from a
            # stale snapshot can still restore a balance that desyncs
            # from persisted fills. No staleness guard is added here:
            # rejecting or adjusting the value would change the method's
            # single-instance 'set' contract for existing callers.
            with closing(self._connect()) as db:
                db.isolation_level = None
                db.execute("BEGIN IMMEDIATE")
                try:
                    db.execute(
                        """INSERT INTO simulator_balances(mint, amount) VALUES(?, ?)
                        ON CONFLICT(mint) DO UPDATE SET amount=excluded.amount""",
                        (mint, str(value)),
                    )
                    # Preserve the original starting balance after manual
                    # adjustments so historical paper-trade P&L is not rebased.
                    db.execute(
                        """INSERT INTO simulator_meta(key, value) VALUES('initial_balance', ?)
                        ON CONFLICT(key) DO NOTHING""",
                        (str(value),),
                    )
                    db.execute("COMMIT")
                except BaseException:
                    db.execute("ROLLBACK")
                    raise
            self._refresh_from_db()
        self.balances[mint] = value
        self._initial_balance_value = str(value)
        self._initial_balance_mint = mint
        self._rebuild_pnl_ledger()
        return {
            "mint": mint,
            "balance": str(value),
            "simulated": True,
            "real_trading": False,
            "transaction_broadcast": False,
        }

    def add_virtual_balance(self, mint, amount):
        """Add explicitly virtual funds to one paper token balance; never touches a real wallet."""
        if not isinstance(mint, str) or not mint.strip() or len(mint.strip()) > 128:
            raise ValueError("A token mint or paper asset symbol (max 128 characters) is required.")
        mint = mint.strip()
        value = decimal_value(amount, "Virtual funding amount")
        if self.db_path is not None:
            # Apply the funding as a delta to the persisted balance read
            # inside a BEGIN IMMEDIATE transaction, so a stale instance
            # cannot erase balance effects persisted by another instance.
            with closing(self._connect()) as db:
                db.isolation_level = None
                db.execute("BEGIN IMMEDIATE")
                try:
                    row = db.execute(
                        "SELECT amount FROM simulator_balances WHERE mint=?",
                        (mint,)).fetchone()
                    updated = exact_decimal_add(Decimal(row[0]) if row else Decimal("0"), value)
                    db.execute(
                        """INSERT INTO simulator_balances(mint, amount) VALUES(?, ?)
                        ON CONFLICT(mint) DO UPDATE SET amount=excluded.amount""",
                        (mint, str(updated)),
                    )
                    db.execute("COMMIT")
                except BaseException:
                    db.execute("ROLLBACK")
                    raise
        else:
            updated = exact_decimal_add(self.balances.get(mint, Decimal("0")), value)
        self.balances[mint] = updated
        return {"mint": mint, "added": str(value), "balance": str(updated),
                "simulated": True, "real_trading": False,
                "transaction_broadcast": False}

    def cancel_order(self, order_id):
        order = self.orders.get(order_id)
        if order is None:
            raise ValueError("Order not found.")
        if order["status"] != "CREATED":
            return {"status": "REJECTED", "reason": "Only unexecuted orders can be cancelled."}
        updated = dict(order, status="CANCELLED", reason="Cancelled before simulated execution.")
        # Assign before persisting: _persist's terminal trim may evict this
        # very order (oldest by rowid), and it must not be resurrected by a
        # post-persist assignment.
        self.orders[order_id] = updated
        try:
            self._persist(updated)
        except _OrderTerminalStateError:
            self._refresh_from_db()
            return {"status": "REJECTED", "reason": "Only unexecuted orders can be cancelled."}
        if self.db_path is None:
            self._trim_terminal_orders()
        # CANCELLED is retryable per the signal-consumption policy: the
        # signal_id is released so create_order can reactivate the row.
        self.processed_signals.discard(order["signal_id"])
        return dict(updated)

    def execute_order(self, order_id, market_price, *, now, max_price_age_seconds=60,
                      slippage_bps=50, fee_bps=10, network_cost=0, rpc_ok=True,
                      min_liquidity_usd=10000, max_liquidity_age_seconds=60,
                      require_liquidity=True):
        order = self.orders.get(order_id)
        if order is None:
            raise ValueError("Order not found.")
        if order["status"] != "CREATED":
            return {"status": "REJECTED", "reason": "Order is not awaiting execution."}
        if not isinstance(rpc_ok, bool) or not rpc_ok:
            return self._wait(order, "RPC/provider data unavailable; retrying without a fill.")
        if not isinstance(market_price, MarketPrice) or market_price.mint != order["asset_mint"]:
            return self._wait(order, "Market price unavailable or for a different token; retrying.")
        if not market_price.is_fresh(max_age_seconds=max_price_age_seconds, now=now):
            return self._wait(order, "Market price is stale; retrying without a fill.")
        if not isinstance(require_liquidity, bool):
            raise ValueError("require_liquidity must be boolean.")
        minimum_liquidity = decimal_value(
            min_liquidity_usd, "Minimum USD liquidity", allow_zero=True
        )
        if (not isinstance(max_liquidity_age_seconds, int)
                or isinstance(max_liquidity_age_seconds, bool)
                or max_liquidity_age_seconds < 0):
            raise ValueError("max_liquidity_age_seconds must be a non-negative integer.")
        if market_price.liquidity_usd is None:
            if require_liquidity:
                return self._wait(order, "Liquidity data unavailable; retrying without a fill.")
        else:
            liquidity_age = market_price.liquidity_age_seconds(now)
            if liquidity_age > max_liquidity_age_seconds:
                return self._wait(order, "Liquidity data is stale; retrying without a fill.")
            if market_price.liquidity_usd < minimum_liquidity:
                return self._wait(order, "Liquidity is below the configured USD minimum; retrying without a fill.")
        for name, value in (("slippage_bps",slippage_bps),("fee_bps",fee_bps)):
            if not isinstance(value,int) or isinstance(value,bool) or not 0 <= value <= 10000:
                raise ValueError(f"{name} must be an integer from 0 to 10000.")
        reference = market_price.price
        multiplier = exact_decimal_divide_by_power_of_ten(
            Decimal(10000 + slippage_bps if order["side"] == "BUY" else 10000 - slippage_bps), 4)
        execution = exact_decimal_multiply(reference, multiplier)
        network = decimal_value(network_cost, "Network cost", allow_zero=True)
        qty = Decimal(order["quantity"])
        # Set when qty is derived from a target notional by division:
        # monetary fill amounts are then rounded back to the operands'
        # resolution (see round_decimal_to_precision) so the E2 all-in
        # debit stays equal to the target. Fills whose quantity was
        # supplied exactly keep fully exact amounts at any size.
        derived_fill_precision = None
        target_notional = (order.get("details") or {}).get("target_notional_usd")
        if target_notional is not None:
            target_value = decimal_value(target_notional, "Target USD paper order size")
            if target_value <= 0:
                return self._reject(order, "Target USD paper order size must be positive.")
            if order["side"] == "BUY":
                # E2 all-in sizing: size the BUY so the total debit
                # (gross + fee + network) equals the target notional exactly,
                # instead of deriving quantity from the reference price and
                # then debiting ~target x 1.006 on top of it.
                all_in_price = exact_decimal_multiply(
                    execution,
                    exact_decimal_divide_by_power_of_ten(Decimal(10000 + fee_bps), 4))
                if target_value <= network:
                    return self._reject(order, "Target USD paper order size does not cover execution costs.")
                qty = divide_decimal(
                    exact_decimal_subtract(target_value, network), all_in_price)
            else:
                qty = divide_decimal(target_value, market_price.price)
            derived_fill_precision = max(
                28, len(target_value.as_tuple().digits),
                len(network.as_tuple().digits),
                len(reference.as_tuple().digits))
            if qty <= 0:
                return self._reject(order, "Target USD paper order size produced an invalid quantity.")
            order["quantity"] = str(qty)
            try:
                self._persist(order)
            except _OrderTerminalStateError:
                self._refresh_from_db()
                return {"status": "REJECTED", "reason": "Order is not awaiting execution."}
        reference = market_price.price
        multiplier = exact_decimal_divide_by_power_of_ten(
            Decimal(10000 + slippage_bps if order["side"] == "BUY" else 10000 - slippage_bps), 4)
        execution = exact_decimal_multiply(reference, multiplier)
        gross = exact_decimal_multiply(qty, execution)
        if derived_fill_precision is not None:
            gross = round_decimal_to_precision(gross, derived_fill_precision)
        fee = exact_decimal_divide_by_power_of_ten(
            exact_decimal_multiply(gross, Decimal(fee_bps)), 4)
        if derived_fill_precision is not None:
            fee = round_decimal_to_precision(fee, derived_fill_precision)
        net = (exact_decimal_add(exact_decimal_add(gross, fee), network)
               if order["side"] == "BUY"
               else exact_decimal_subtract(exact_decimal_subtract(gross, fee), network))
        if derived_fill_precision is not None:
            net = round_decimal_to_precision(net, derived_fill_precision)
        if net < 0:
            return self._reject(order, "Costs exceed simulated sale proceeds.")
        balances = dict(self.balances)
        asset_balance = balances.get(order["asset_mint"], Decimal("0"))
        quote_balance = balances.get(order["quote_mint"], Decimal("0"))
        # E5: the fill may spend this order's own reservation, but funds
        # encumbered by EARLIER live orders are not available to it
        # (first-come-first-served; later orders' reservations do not
        # block it). In DB mode _persist re-checks this authoritatively
        # in-transaction against persisted rows.
        if order["side"] == "BUY":
            if exact_decimal_subtract(quote_balance, self._reserved_before(
                    order["quote_mint"], order_id)) < net:
                return self._reject(order, "Insufficient simulated quote balance.")
            balances[order["quote_mint"]] = exact_decimal_subtract(quote_balance, net)
            balances[order["asset_mint"]] = exact_decimal_add(asset_balance, qty)
        else:
            if exact_decimal_subtract(asset_balance, self._reserved_before(
                    order["asset_mint"], order_id)) < qty:
                return self._reject(order, "Insufficient simulated asset balance.")
            balances[order["asset_mint"]] = exact_decimal_subtract(asset_balance, qty)
            balances[order["quote_mint"]] = exact_decimal_add(quote_balance, net)
        fill = {"fill_id":str(uuid.uuid4()),"order_id":order_id,"asset_mint":order["asset_mint"],
                "quantity":str(qty),"reference_price":str(reference),"execution_price":str(execution),
                "gross_quote":str(gross),"fee":str(fee),"network_cost":str(network),"net_quote":str(net),
                "currency":"USD","price_source":market_price.source,"price_timestamp":market_price.observed_at,
                "price_age_seconds":market_price.age_seconds(now),"slippage_bps":slippage_bps,
                "created_at":now}
        updated = dict(order, status="FILLED", reason=None, details={**order["details"],
                       "execution_state":"FILLED",
                       "reference_price":str(reference),"execution_price":str(execution),
                       "fee":str(fee),"network_cost":str(network),"fill_id":fill["fill_id"]})
        # D1: persist the fill's per-mint DELTAS against freshly-read DB
        # balances inside the persist transaction (not this instance's
        # possibly stale balances dict), so persisted balances always
        # equal the balance effects of ALL persisted fills.
        if order["side"] == "BUY":
            balance_deltas = {order["quote_mint"]: exact_decimal_negate(net), order["asset_mint"]: qty}
        else:
            balance_deltas = {order["asset_mint"]: exact_decimal_negate(qty), order["quote_mint"]: net}
        try:
            fresh_balances = self._persist(
                updated,
                balances=balances if self.db_path is None else None,
                fill=fill,
                balance_deltas=balance_deltas if self.db_path is not None else None)
        except _OrderTerminalStateError:
            # A fresher instance already filled this order; sync and
            # report the usual not-awaiting-execution rejection.
            self._refresh_from_db()
            return {"status": "REJECTED", "reason": "Order is not awaiting execution."}
        except _InsufficientPersistedBalanceError:
            # The DB-authoritative balances cannot fund this fill even
            # though this instance's stale snapshot could. Sync, then
            # terminally reject (retryable via the D2 policy).
            self._refresh_from_db()
            refreshed_order = self.orders.get(order_id, order)
            reason = ("Insufficient simulated quote balance." if order["side"] == "BUY"
                      else "Insufficient simulated asset balance.")
            return self._reject(refreshed_order, reason)
        self.orders[order_id] = updated
        self.balances = fresh_balances if fresh_balances is not None else balances
        fill["side"] = order["side"]
        fill["quote_mint"] = order["quote_mint"]
        self.fills.append(fill)
        if self.db_path is None:
            # No database: _persist could not trim, so enforce the cap on the
            # in-memory history as well (report() must stay within the cap).
            excess = len(self.fills) - self.max_history_entries
            if excess > 0:
                self._evict_fills(self.fills[:excess])
            self._trim_terminal_orders()
        self._rebuild_pnl_ledger()
        if self.db_path is not None:
            # Pull in any orders/fills/balances another instance persisted
            # so this instance's in-memory state matches the DB exactly.
            self._refresh_from_db()
        return {"status":"FILLED","simulated":True,"real_trading":False,
                "transaction_broadcast":False,"order":dict(updated),"fill":dict(fill)}

    def _wait(self, order, reason):
        """Keep transient provider/data failures retryable; never fabricate a fill."""
        updated = dict(order, status="CREATED", reason=reason,
                       details={**order["details"], "execution_state":"WAITING_FOR_MARKET_DATA"})
        try:
            self._persist(updated)
        except _OrderTerminalStateError:
            self._refresh_from_db()
            return {"status":"REJECTED","reason":"Order is not awaiting execution.",
                    "simulated":True,"real_trading":False,"transaction_broadcast":False}
        self.orders[order["order_id"]] = updated
        return {"status":"WAITING_FOR_MARKET_DATA","reason":reason,
                "simulated":True,"real_trading":False,"transaction_broadcast":False}

    def _reject(self, order, reason):
        updated = dict(order, status="REJECTED", reason=reason,
                       details={**order["details"], "execution_state":"REJECTED"})
        # Assign before persisting, as in cancel_order: _persist's terminal
        # trim may evict this order and it must not be resurrected.
        self.orders[order["order_id"]] = updated
        try:
            self._persist(updated)
        except _OrderTerminalStateError:
            self._refresh_from_db()
            return {"status":"REJECTED","reason":"Order is not awaiting execution.",
                    "real_trading":False,"transaction_broadcast":False}
        if self.db_path is None:
            self._trim_terminal_orders()
        # REJECTED is terminal for this order but, per the
        # signal-consumption policy, does NOT consume the signal_id:
        # release it so create_order can reactivate the same row.
        self.processed_signals.discard(order["signal_id"])
        return {"status":"REJECTED","reason":reason,"real_trading":False,"transaction_broadcast":False}

    def _rebuild_pnl_ledger(self):
        """Recalculate realized P&L from persisted fills in stable order.

        The ledger is first seeded from the PnL checkpoint (the net effect of
        fills evicted by the history cap), then only the retained fills are
        replayed on top, so trimming history never changes PnL.
        """
        from engine.pnl import AverageCostLedger
        ledger = AverageCostLedger()
        self._seed_pnl_ledger(ledger)
        events = self._replay_fills(ledger, self.fills)
        self.pnl_ledger = ledger
        self.pnl_events = events

    def pnl_summary(self):
        by_mint = {}
        # Realised PnL from evicted SELLs lives in the checkpoint; seed the
        # totals with it so capped history still reports full realised PnL.
        for mint, entry in self._pnl_checkpoint.items():
            if entry["realized_events"] > 0:
                by_mint[mint] = {"realized_pnl": entry["realized_pnl"],
                                 "complete": entry["realized_complete"],
                                 "currency": "USD"}
        for event in self.pnl_events:
            if event["type"] != "SELL":
                continue
            mint = event["mint"]
            item = by_mint.setdefault(mint, {"realized_pnl": Decimal("0"), "complete": True,
                                               "currency": "USD"})
            if event["realized_pnl"] is None:
                item["complete"] = False
            else:
                item["realized_pnl"] = exact_decimal_add(
                    item["realized_pnl"], Decimal(event["realized_pnl"]))
        realized = {
            mint: {"pnl": str(item["realized_pnl"]) if item["complete"] else None,
                   "status": "calculated" if item["complete"] else "unknown_cost_basis",
                   "currency": item["currency"]}
            for mint, item in sorted(by_mint.items())
        }
        return {"cost_basis_method": "average_cost", "currency": "USD",
                "realized_by_mint": realized,
                "unrealized_status": "unavailable_no_verified_fresh_market_price",
                "unrealized_note": "No verified market-price provider is connected to the simulator."}

    def _stored_initial_balance(self):
        if self.db_path is None or not self.db_path.is_file():
            return None
        try:
            with closing(self._connect()) as db:
                row = db.execute("SELECT value FROM simulator_meta WHERE key='initial_balance'").fetchone()
            return row[0] if row else None
        except sqlite3.Error:
            return None

    def report(self):
        return {"mode":"PAPER_SIMULATION","simulated":True,"real_wallet_balances_included":False,
                "real_trading":False,"transaction_broadcast":False,
                "balances":{mint:str(amount) for mint,amount in self.balances.items()},
                "reserved_balances":{mint:str(self.reserved_balance(mint))
                                      for mint in self.balances},
                "available_balances":{mint:str(self.available_balance(mint))
                                       for mint in self.balances},
                "reservations":self.reservations(),
                "initial_balance": self._stored_initial_balance(),
                "orders":[dict(order) for order in self.orders.values()],
                "fills":[dict(fill) for fill in self.fills],
                "pnl":self.pnl_summary()}
