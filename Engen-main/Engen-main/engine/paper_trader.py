"""Paper trading with optional SQLite persistence. Never submits real trades."""

import sqlite3
from collections.abc import Mapping
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from engine.pnl import (
    exact_decimal_add, exact_decimal_divide_by_power_of_ten,
    exact_decimal_multiply, exact_decimal_negate, exact_decimal_subtract,
)

PAPER_HISTORY_LIMIT = 100


class _DuplicateSignatureError(Exception):
    """The signature is already persisted in the paper ledger.

    Raised inside the persist transaction when this instance's in-memory
    dedup set is stale (e.g. another instance sharing the same db_path
    already filled the signature). ``process`` translates it into the
    normal DUPLICATE result; it never escapes to callers.
    """


class PaperTrader:
    """Simulate swaps and optionally persist the paper ledger in SQLite."""

    # Default cap on stored paper-trade history (latest trades, FIFO).
    PAPER_HISTORY_LIMIT = PAPER_HISTORY_LIMIT

    def __init__(self, initial_balances=None, db_path=None, *,
                 max_position_pct=None, max_open_positions=None,
                 paper_history_limit=PAPER_HISTORY_LIMIT):
        if initial_balances is None:
            initial_balances = {}
        if not isinstance(initial_balances, Mapping):
            raise ValueError("Initial balances must be a mapping.")

        self.balances = {}
        for mint, amount in initial_balances.items():
            if not isinstance(mint, str) or not mint:
                raise ValueError("Each balance needs a valid token mint.")
            try:
                quantity = Decimal(str(amount))
            except Exception as exc:
                raise ValueError("Invalid initial balance.") from exc
            if not quantity.is_finite() or quantity < 0:
                raise ValueError("Initial balances must be finite and non-negative.")
            self.balances[mint] = quantity

        if max_position_pct is None:
            self.max_position_pct = None
        else:
            try:
                limit = Decimal(str(max_position_pct))
            except Exception as exc:
                raise ValueError("Maximum position percentage must be numeric.") from exc
            if not limit.is_finite() or limit <= 0 or limit > 100:
                raise ValueError("Maximum position percentage must be greater than 0 and at most 100.")
            self.max_position_pct = limit

        if max_open_positions is not None and (
            not isinstance(max_open_positions, int)
            or isinstance(max_open_positions, bool)
            or not 1 <= max_open_positions <= 100
        ):
            raise ValueError("Maximum open positions must be an integer from 1 to 100.")
        self.max_open_positions = max_open_positions

        if (
            not isinstance(paper_history_limit, int)
            or isinstance(paper_history_limit, bool)
            or paper_history_limit < 1
        ):
            raise ValueError("Paper history limit must be a positive integer.")
        self.paper_history_limit = paper_history_limit

        self.processed_signatures = set()
        self.trades = []
        self.db_path = Path(db_path) if db_path is not None else None

        if self.db_path is not None:
            self._initialize_storage()

    def _connect(self):
        return sqlite3.connect(self.db_path)

    def _initialize_storage(self):
        """Create the ledger and restore previously saved state, if any."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        with closing(self._connect()) as connection:
            with connection:
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS paper_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                """)
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS paper_balances (
                        mint TEXT PRIMARY KEY,
                        amount TEXT NOT NULL
                    )
                """)
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS paper_trades (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        signature TEXT NOT NULL UNIQUE,
                        side TEXT NOT NULL,
                        asset_mint TEXT NOT NULL,
                        asset_amount TEXT NOT NULL,
                        quote_mint TEXT NOT NULL,
                        quote_amount TEXT NOT NULL,
                        status TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                # Dedup must survive history eviction: processed signatures
                # live in their own (uncapped) table, separate from the
                # capped paper_trades history.
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS paper_processed_signatures (
                        signature TEXT PRIMARY KEY,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                # Migration for old DBs: backfill dedup from existing
                # paper_trades BEFORE pruning, so no signature is lost.
                connection.execute("""
                    INSERT OR IGNORE INTO paper_processed_signatures
                        (signature, created_at)
                    SELECT signature, created_at FROM paper_trades
                """)
                # Prune pre-existing over-cap DBs on startup.
                # paper_trades is a single-account ledger in this class
                # (no profile column), so the cap is global for this store.
                connection.execute("""
                    DELETE FROM paper_trades
                    WHERE id NOT IN (
                        SELECT id FROM paper_trades
                        ORDER BY id DESC LIMIT ?
                    )
                """, (self.paper_history_limit,))

                initialized = connection.execute(
                    "SELECT value FROM paper_meta WHERE key = 'initialized'"
                ).fetchone()

                if initialized is None:
                    # Seed the account only once. Restarts must not reset it.
                    connection.executemany(
                        "INSERT INTO paper_balances (mint, amount) VALUES (?, ?)",
                        [
                            (mint, str(amount))
                            for mint, amount in self.balances.items()
                        ],
                    )
                    connection.execute(
                        "INSERT INTO paper_meta (key, value) VALUES ('initialized', '1')"
                    )
                else:
                    rows = connection.execute(
                        "SELECT mint, amount FROM paper_balances"
                    ).fetchall()
                    self.balances = {
                        mint: Decimal(amount) for mint, amount in rows
                    }

                rows = connection.execute("""
                    SELECT signature, side, asset_mint, asset_amount,
                           quote_mint, quote_amount, status
                    FROM paper_trades
                    ORDER BY id
                """).fetchall()

                self.trades = [
                    {
                        "signature": row[0],
                        "side": row[1],
                        "asset_mint": row[2],
                        "asset_amount": row[3],
                        "quote_mint": row[4],
                        "quote_amount": row[5],
                        "status": row[6],
                    }
                    for row in rows
                ]
                # Dedup comes from the uncapped signatures table (union
                # with retained trades is a safety net), NOT only from
                # the capped paper_trades history.
                dedup_rows = connection.execute("""
                    SELECT signature FROM paper_processed_signatures
                    UNION
                    SELECT signature FROM paper_trades
                """).fetchall()
                self.processed_signatures = {
                    row[0] for row in dedup_rows
                }

    def _persist_trade(self, trade, balances):
        """Save the balance changes and trade together in one transaction."""
        if self.db_path is None:
            return

        with closing(self._connect()) as connection:
            with connection:
                # The DB is the dedup authority, not this instance's
                # (possibly stale) in-memory set. BEGIN IMMEDIATE takes
                # the write lock up front, so the check below and the
                # inserts that follow are one atomic unit: no other
                # writer can slip the same signature in between them.
                connection.execute("BEGIN IMMEDIATE")

                # If the signature is already recorded — in the uncapped
                # dedup table or in the retained trade history — this is
                # a duplicate. Raising rolls the whole transaction back,
                # so no balance or trade state is written.
                already_recorded = connection.execute("""
                    SELECT 1 FROM paper_processed_signatures
                    WHERE signature = ?
                    UNION
                    SELECT 1 FROM paper_trades
                    WHERE signature = ?
                    LIMIT 1
                """, (trade["signature"], trade["signature"])).fetchone()
                if already_recorded is not None:
                    raise _DuplicateSignatureError(trade["signature"])

                connection.executemany("""
                    INSERT INTO paper_balances (mint, amount)
                    VALUES (?, ?)
                    ON CONFLICT(mint) DO UPDATE SET amount = excluded.amount
                """, [
                    (mint, str(amount))
                    for mint, amount in balances.items()
                ])

                # Record dedup in the same transaction as the trade, in
                # the uncapped table, so eviction never loses it.
                connection.execute("""
                    INSERT OR IGNORE INTO paper_processed_signatures
                        (signature)
                    VALUES (?)
                """, (trade["signature"],))

                try:
                    connection.execute("""
                        INSERT INTO paper_trades (
                            signature, side, asset_mint, asset_amount,
                            quote_mint, quote_amount, status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (
                        trade["signature"],
                        trade["side"],
                        trade["asset_mint"],
                        trade["asset_amount"],
                        trade["quote_mint"],
                        trade["quote_amount"],
                        trade["status"],
                    ))
                except sqlite3.IntegrityError as exc:
                    # Defensive: should be unreachable given the check
                    # above under BEGIN IMMEDIATE, but a UNIQUE failure
                    # on the trade signature is a duplicate, not a crash.
                    raise _DuplicateSignatureError(
                        trade["signature"]
                    ) from exc

                # FIFO eviction: keep only the latest paper_history_limit
                # trades. paper_trades is a single-account ledger in this
                # class (no profile column), so the cap is global for
                # this store. paper_balances are deliberately untouched.
                connection.execute("""
                    DELETE FROM paper_trades
                    WHERE id NOT IN (
                        SELECT id FROM paper_trades
                        ORDER BY id DESC LIMIT ?
                    )
                """, (self.paper_history_limit,))

    @staticmethod
    def _delta_for_mint(changes, mint):
        selected = [
            item for item in changes
            if isinstance(item, Mapping) and item.get("mint") == mint
        ]
        if not selected:
            return None

        decimals = None
        raw_total = 0

        for item in selected:
            raw = item.get("delta_amount")
            places = item.get("decimals")

            if (
                not isinstance(raw, str)
                or not raw
                or raw in ("-", "+")
                or not raw.lstrip("-").isdigit()
                or not isinstance(places, int)
                or isinstance(places, bool)
                or places < 0
            ):
                return None

            if decimals is None:
                decimals = places
            elif decimals != places:
                return None

            raw_total += int(raw)

        return exact_decimal_divide_by_power_of_ten(Decimal(raw_total), decimals)

    def process(self, result):
        """Process one successful candidate without submitting a real trade."""
        if not isinstance(result, Mapping):
            return {"status": "SKIPPED", "reason": "Invalid transaction result."}

        signature = result.get("signature")
        if not isinstance(signature, str) or not signature.strip():
            return {"status": "SKIPPED", "reason": "Missing transaction signature."}

        if signature in self.processed_signatures:
            return {"status": "DUPLICATE", "signature": signature}

        if result.get("available") is not True or result.get("status") != "success":
            return {
                "status": "SKIPPED",
                "reason": "Transaction is unavailable or unsuccessful.",
            }

        signal = result.get("trade_signal")
        if not isinstance(signal, Mapping):
            return {"status": "SKIPPED", "reason": "No trade signal."}

        action = signal.get("classification")
        if action not in ("BUY_CANDIDATE", "SELL_CANDIDATE"):
            return {
                "status": "SKIPPED",
                "reason": "Signal is not a supported buy or sell.",
            }

        assets = signal.get("asset_mints")
        quotes = signal.get("quote_mints")
        changes = result.get("token_balance_changes")

        if (
            not isinstance(assets, list)
            or len(assets) != 1
            or not isinstance(quotes, list)
            or len(quotes) != 1
            or not isinstance(changes, list)
        ):
            return {
                "status": "SKIPPED",
                "reason": "Only one asset and one quote token are supported.",
            }

        asset_mint, quote_mint = assets[0], quotes[0]
        if (
            not isinstance(asset_mint, str)
            or not isinstance(quote_mint, str)
            or asset_mint == quote_mint
        ):
            return {"status": "SKIPPED", "reason": "Invalid token mints."}

        asset_delta = self._delta_for_mint(changes, asset_mint)
        quote_delta = self._delta_for_mint(changes, quote_mint)

        if asset_delta is None or quote_delta is None:
            return {
                "status": "SKIPPED",
                "reason": "Token amounts are unavailable or invalid.",
            }

        asset_balance = self.balances.get(asset_mint, Decimal("0"))
        quote_balance = self.balances.get(quote_mint, Decimal("0"))

        if action == "BUY_CANDIDATE":
            if asset_delta <= 0 or quote_delta >= 0:
                return {"status": "SKIPPED", "reason": "Buy direction is inconsistent."}

            asset_amount = asset_delta
            quote_amount = exact_decimal_negate(quote_delta)
            if self.max_position_pct is not None:
                max_quote_spend = exact_decimal_divide_by_power_of_ten(
                    exact_decimal_multiply(quote_balance, self.max_position_pct), 2)
                if quote_amount > max_quote_spend:
                    return {
                        "status": "REJECTED",
                        "reason": "Buy exceeds this profile's maximum position percentage.",
                    }
            if self.max_open_positions is not None and asset_balance <= 0:
                open_positions = sum(
                    1 for mint, amount in self.balances.items()
                    if mint != quote_mint and amount > 0
                )
                if open_positions >= self.max_open_positions:
                    return {
                        "status": "REJECTED",
                        "reason": "This profile's maximum open paper positions has been reached.",
                    }
            if quote_balance < quote_amount:
                return {"status": "REJECTED", "reason": "Insufficient paper quote balance."}

            new_asset_balance = exact_decimal_add(asset_balance, asset_amount)
            new_quote_balance = exact_decimal_subtract(quote_balance, quote_amount)
            side = "BUY"
        else:
            if asset_delta >= 0 or quote_delta <= 0:
                return {"status": "SKIPPED", "reason": "Sell direction is inconsistent."}

            asset_amount = exact_decimal_negate(asset_delta)
            quote_amount = quote_delta
            if asset_balance < asset_amount:
                return {"status": "REJECTED", "reason": "Insufficient paper asset balance."}

            new_asset_balance = exact_decimal_subtract(asset_balance, asset_amount)
            new_quote_balance = exact_decimal_add(quote_balance, quote_amount)
            side = "SELL"

        trade = {
            "signature": signature,
            "side": side,
            "asset_mint": asset_mint,
            "asset_amount": str(asset_amount),
            "quote_mint": quote_mint,
            "quote_amount": str(quote_amount),
            "status": "PAPER_FILLED",
        }

        new_balances = dict(self.balances)
        new_balances[asset_mint] = new_asset_balance
        new_balances[quote_mint] = new_quote_balance

        # Persist first, so a database error cannot partially update memory.
        # In-memory balances/trades are only committed after this returns,
        # so a duplicate detected by the DB needs no in-memory rollback:
        # just learn the signature and report the duplicate.
        try:
            self._persist_trade(trade, new_balances)
        except _DuplicateSignatureError:
            self.processed_signatures.add(signature)
            return {"status": "DUPLICATE", "signature": signature}

        self.balances = new_balances
        self.processed_signatures.add(signature)
        self.trades.append(trade)
        # Mirror the storage cap in memory (latest trades only, FIFO),
        # while processed_signatures above keeps ALL signatures.
        if len(self.trades) > self.paper_history_limit:
            del self.trades[: len(self.trades) - self.paper_history_limit]
        return trade

    def get_balances(self):
        """Return a safe copy of virtual balances as strings."""
        return {mint: str(amount) for mint, amount in self.balances.items()}


if __name__ == "__main__":
    print("PaperTrader module loaded successfully.")