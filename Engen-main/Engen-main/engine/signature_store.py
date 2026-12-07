
import json
import sqlite3
from contextlib import closing
from pathlib import Path


DEFAULT_DB_PATH = Path("data/signatures.db")

# Maximum number of source-wallet transaction payloads retained per wallet
# in ``transaction_records``. Older payloads are evicted FIFO (by first
# insertion). This cap applies ONLY to ``transaction_records``; the
# ``seen_signatures`` dedup/idempotency set is never evicted, so an evicted
# payload can never cause an old trade to be re-copied.
SOURCE_TX_HISTORY_LIMIT = 1000


class SignatureStore:
    """Persist wallet signatures and processing status in SQLite."""

    def __init__(self, db_path=DEFAULT_DB_PATH,
                 source_history_limit=SOURCE_TX_HISTORY_LIMIT):
        if (not isinstance(source_history_limit, int)
                or isinstance(source_history_limit, bool)
                or source_history_limit < 1):
            raise ValueError(
                "source_history_limit must be a positive integer."
            )
        self.db_path = Path(db_path)
        self.source_history_limit = source_history_limit
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self):
        return sqlite3.connect(self.db_path)

    def _initialize(self):
        with closing(self._connect()) as connection:
            with connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS seen_signatures (
                        wallet_address TEXT NOT NULL,
                        signature TEXT NOT NULL,
                        first_seen_at TEXT NOT NULL
                            DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (wallet_address, signature)
                    )
                    """
                )

                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS wallet_baselines (
                        wallet_address TEXT PRIMARY KEY,
                        initialized_at TEXT NOT NULL
                            DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )

                columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(seen_signatures)"
                    ).fetchall()
                }

                migrations = {
                    "status": "TEXT NOT NULL DEFAULT 'processed'",
                    "attempts": "INTEGER NOT NULL DEFAULT 0",
                    "slot": "INTEGER",
                    "last_checked_at": "TEXT",
                    "error_stage": "TEXT",
                    "error_code": "TEXT",
                    "error_message": "TEXT",
                }
                for column, definition in migrations.items():
                    if column not in columns:
                        connection.execute(
                            "ALTER TABLE seen_signatures ADD COLUMN "
                            + column + " " + definition
                        )

                connection.execute("""
                    CREATE TABLE IF NOT EXISTS wallet_positions (
                        wallet_address TEXT PRIMARY KEY,
                        slot INTEGER,
                        signature TEXT,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)

                connection.execute("""
                    CREATE TABLE IF NOT EXISTS transaction_records (
                        wallet_address TEXT NOT NULL,
                        signature TEXT NOT NULL,
                        raw_transaction_json TEXT,
                        processing_status TEXT NOT NULL,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (wallet_address, signature)
                    )
                """)

                # Monotonic insertion sequence for transaction_records.
                # transaction_records has no autoincrement id, so FIFO
                # eviction needs an explicit ordering column. Existing
                # rows are backfilled from rowid (insertion order for the
                # pre-existing table); new rows get seq = counter + 1 from
                # the meta table. An upsert of an existing row must never
                # touch its seq: eviction is FIFO by first insertion, not
                # LRU by last update.
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS signature_store_meta (
                        key TEXT PRIMARY KEY,
                        value INTEGER NOT NULL
                    )
                """)

                record_columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(transaction_records)"
                    ).fetchall()
                }
                if "seq" not in record_columns:
                    connection.execute(
                        "ALTER TABLE transaction_records "
                        "ADD COLUMN seq INTEGER"
                    )

                connection.execute(
                    "UPDATE transaction_records SET seq = rowid "
                    "WHERE seq IS NULL"
                )

                # Seed/raise the counter to at least the highest seq in
                # use so a reopened (or migrated) database never reuses
                # a seq value, which would corrupt FIFO order.
                connection.execute(
                    """
                    INSERT INTO signature_store_meta (key, value)
                    VALUES (
                        'transaction_record_seq',
                        COALESCE(
                            (SELECT MAX(seq) FROM transaction_records), 0
                        )
                    )
                    ON CONFLICT(key) DO UPDATE SET
                        value = MAX(
                            signature_store_meta.value, excluded.value
                        )
                    """
                )

                connection.execute("""
                    CREATE INDEX IF NOT EXISTS
                        idx_transaction_records_wallet_seq
                    ON transaction_records (wallet_address, seq)
                """)

                # Prune databases that already exceed the cap (e.g. rows
                # written before this cap existed, or a store reopened
                # with a lower limit).
                self._prune_transaction_records(connection)

    def _prune_transaction_records(self, connection, wallet_address=None):
        """Delete oldest transaction_records rows beyond the per-wallet cap.

        Eviction is by first insertion first out, ordered by
        ``COALESCE(seq, rowid)`` (then ``rowid`` as tie-breaker). Only
        ``transaction_records`` payloads are removed; ``seen_signatures``
        is deliberately untouched so dedup/idempotency survives eviction.
        Must be called inside the caller's transaction.

        The DELETE is row-based (``rowid NOT IN (SELECT rowid ...)``),
        not value-based on ``seq``: two rows that happen to share a
        ``seq`` value (mixed-version data, backfill artefacts) are
        evicted individually, so duplicates cannot defeat the cap, and
        rows with ``seq IS NULL`` (e.g. written by an old writer after
        this store was opened) are evictable by insertion (rowid)
        order instead of being kept forever by ``NULL NOT IN (...)``
        evaluating to UNKNOWN.
        """
        if wallet_address is not None:
            wallets = [wallet_address]
        else:
            wallets = [
                row[0]
                for row in connection.execute(
                    "SELECT DISTINCT wallet_address FROM transaction_records"
                ).fetchall()
            ]
        for wallet in wallets:
            connection.execute(
                """
                DELETE FROM transaction_records
                WHERE wallet_address = ?
                  AND rowid NOT IN (
                      SELECT rowid
                      FROM transaction_records
                      WHERE wallet_address = ?
                      ORDER BY COALESCE(seq, rowid) DESC, rowid DESC
                      LIMIT ?
                  )
                """,
                (wallet, wallet, self.source_history_limit),
            )

    @staticmethod
    def _validate_wallet(wallet_address):
        if not isinstance(wallet_address, str) or not wallet_address.strip():
            raise ValueError("A public wallet address is required.")

    @staticmethod
    def _validate_signature(signature):
        if not isinstance(signature, str) or not signature.strip():
            raise ValueError("A transaction signature is required.")

    def has_baseline(self, wallet_address):
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT 1
                FROM wallet_baselines
                WHERE wallet_address = ?
                LIMIT 1
                """,
                (wallet_address,),
            ).fetchone()

        return row is not None

    def mark_baseline(self, wallet_address):
        self._validate_wallet(wallet_address)

        with closing(self._connect()) as connection:
            with connection:
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO wallet_baselines
                        (wallet_address)
                    VALUES (?)
                    """,
                    (wallet_address,),
                )
                created = cursor.rowcount == 1

        return created

    def has_seen(self, wallet_address, signature):
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT 1
                FROM seen_signatures
                WHERE wallet_address = ?
                  AND signature = ?
                LIMIT 1
                """,
                (wallet_address, signature),
            ).fetchone()

        return row is not None

    def get_status(self, wallet_address, signature):
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT status
                FROM seen_signatures
                WHERE wallet_address = ?
                  AND signature = ?
                LIMIT 1
                """,
                (wallet_address, signature),
            ).fetchone()

        return row[0] if row else None

    def save(self, wallet_address, signature, slot=None):
        self._validate_wallet(wallet_address)
        self._validate_signature(signature)
        if slot is not None and (
            not isinstance(slot, int) or isinstance(slot, bool) or slot < 0
        ):
            raise ValueError("Slot must be a non-negative integer.")

        with closing(self._connect()) as connection:
            with connection:
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO seen_signatures
                        (wallet_address, signature, status, slot)
                    VALUES (?, ?, 'pending', ?)
                    """,
                    (wallet_address, signature, slot),
                )
                saved = cursor.rowcount == 1

        return saved

    def save_many(self, wallet_address, signatures):
        saved = 0

        for signature in signatures:
            if self.save(wallet_address, signature):
                saved += 1

        return saved

    def mark_processed(self, wallet_address, signature):
        self._validate_wallet(wallet_address)
        self._validate_signature(signature)

        with closing(self._connect()) as connection:
            with connection:
                cursor = connection.execute(
                    """
                    UPDATE seen_signatures
                    SET status = 'processed',
                        last_checked_at = CURRENT_TIMESTAMP,
                        error_stage = NULL,
                        error_code = NULL,
                        error_message = NULL
                    WHERE wallet_address = ?
                      AND signature = ?
                    """,
                    (wallet_address, signature),
                )
                connection.execute(
                    """UPDATE transaction_records
                       SET processing_status = 'processed',
                           updated_at = CURRENT_TIMESTAMP
                       WHERE wallet_address = ? AND signature = ?""",
                    (wallet_address, signature),
                )
                position = connection.execute(
                    "SELECT slot FROM seen_signatures WHERE wallet_address = ? AND signature = ?",
                    (wallet_address, signature),
                ).fetchone()
                if position and position[0] is not None:
                    connection.execute(
                        """INSERT INTO wallet_positions (wallet_address, slot, signature)
                           VALUES (?, ?, ?)
                           ON CONFLICT(wallet_address) DO UPDATE SET
                             slot = CASE
                               WHEN wallet_positions.slot IS NULL OR excluded.slot >= wallet_positions.slot
                               THEN excluded.slot ELSE wallet_positions.slot END,
                             signature = CASE
                               WHEN wallet_positions.slot IS NULL OR excluded.slot >= wallet_positions.slot
                               THEN excluded.signature ELSE wallet_positions.signature END,
                             updated_at = CURRENT_TIMESTAMP""",
                        (wallet_address, position[0], signature),
                    )

        return cursor.rowcount == 1


    def record_failure(
        self, wallet_address, signature, stage, code, message,
        max_attempts=5,
    ):
        """Record a bounded retry state; repeated failures need manual review."""
        self._validate_wallet(wallet_address)
        self._validate_signature(signature)
        if not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer.")
        allowed_stages = {"discovery", "rpc_fetch", "interpretation", "paper_simulation", "persistence"}
        if stage not in allowed_stages:
            raise ValueError("Invalid processing stage.")
        safe_code = code if isinstance(code, str) and code else "processing_error"
        safe_message = message if isinstance(message, str) else "Processing failed."
        safe_message = safe_message[:300]
        with closing(self._connect()) as connection:
            with connection:
                row = connection.execute(
                    "SELECT attempts FROM seen_signatures WHERE wallet_address = ? AND signature = ?",
                    (wallet_address, signature),
                ).fetchone()
                if row is None:
                    connection.execute(
                        "INSERT INTO seen_signatures (wallet_address, signature, status, attempts) VALUES (?, ?, 'pending', 0)",
                        (wallet_address, signature),
                    )
                    attempts = 0
                else:
                    attempts = row[0]
                attempts += 1
                status = "needs_review" if attempts >= max_attempts else "pending"
                connection.execute(
                    """UPDATE seen_signatures
                       SET status = ?, attempts = ?, last_checked_at = CURRENT_TIMESTAMP,
                           error_stage = ?, error_code = ?, error_message = ?
                       WHERE wallet_address = ? AND signature = ?""",
                    (status, attempts, stage, safe_code, safe_message, wallet_address, signature),
                )
        return {"status": status, "attempts": attempts}

    def save_transaction_record(
        self, wallet_address, signature, raw_transaction=None,
        processing_status="observed",
    ):
        """Idempotently preserve public transaction data for investigation."""
        self._validate_wallet(wallet_address)
        self._validate_signature(signature)
        if processing_status not in {"observed", "incomplete", "failed", "processed", "needs_review"}:
            raise ValueError("Invalid transaction processing status.")
        raw_json = None if raw_transaction is None else json.dumps(
            raw_transaction, sort_keys=True, separators=(",", ":"), default=str
        )
        with closing(self._connect()) as connection:
            with connection:
                # BEGIN IMMEDIATE takes the write lock BEFORE the
                # existence check below, so the whole
                # check-allocate-insert-prune sequence is one atomic
                # unit: no concurrent writer can slip the same new
                # (wallet, signature) in between the SELECT and the
                # INSERT and turn the second writer's insert into an
                # unhandled sqlite3.IntegrityError. (A deferred
                # transaction would only take the lock at the first
                # write, which is exactly the window the race used.)
                # This is the same pattern _persist_trade uses on the
                # paper-history cap.
                connection.execute("BEGIN IMMEDIATE")
                existing = connection.execute(
                    """SELECT seq FROM transaction_records
                       WHERE wallet_address = ? AND signature = ?""",
                    (wallet_address, signature),
                ).fetchone()
                if existing is None:
                    # New payload: allocate the next monotonic seq from
                    # the persistent counter. Using a stored counter
                    # (rather than MAX(seq) + 1) keeps seq values unique
                    # and increasing even across restarts/evictions.
                    connection.execute(
                        """INSERT INTO signature_store_meta (key, value)
                           VALUES ('transaction_record_seq', 1)
                           ON CONFLICT(key) DO UPDATE SET
                             value = signature_store_meta.value + 1"""
                    )
                    seq = connection.execute(
                        """SELECT value FROM signature_store_meta
                           WHERE key = 'transaction_record_seq'"""
                    ).fetchone()[0]
                    # Belt-and-braces on top of BEGIN IMMEDIATE: if a
                    # writer that does not take the lock first (e.g. an
                    # old binary) still lands the same row first, the
                    # ON CONFLICT clause turns this insert into an
                    # idempotent payload update instead of raising
                    # IntegrityError. The DO UPDATE deliberately does
                    # NOT assign seq, so the conflicting row keeps its
                    # original seq / FIFO position; the seq allocated
                    # above is simply skipped (a harmless gap — the
                    # counter only ever moves forward, so no seq value
                    # is ever handed out twice). For a genuinely new
                    # row the pre-allocated seq is stored as intended.
                    connection.execute(
                        """INSERT INTO transaction_records
                           (wallet_address, signature, raw_transaction_json,
                            processing_status, seq)
                           VALUES (?, ?, ?, ?, ?)
                           ON CONFLICT(wallet_address, signature)
                           DO UPDATE SET
                             raw_transaction_json =
                                 COALESCE(excluded.raw_transaction_json,
                                          transaction_records.raw_transaction_json),
                             processing_status = excluded.processing_status,
                             updated_at = CURRENT_TIMESTAMP""",
                        (wallet_address, signature, raw_json,
                         processing_status, seq),
                    )
                else:
                    # Existing payload: idempotent upsert of the payload
                    # only. seq is intentionally NOT updated, so a
                    # re-save does not refresh the row's FIFO position.
                    connection.execute(
                        """UPDATE transaction_records
                           SET raw_transaction_json =
                                 COALESCE(?, raw_transaction_json),
                               processing_status = ?,
                               updated_at = CURRENT_TIMESTAMP
                           WHERE wallet_address = ? AND signature = ?""",
                        (raw_json, processing_status,
                         wallet_address, signature),
                    )
                # Evict oldest payloads for this wallet beyond the cap,
                # in the same transaction as the insert.
                self._prune_transaction_records(
                    connection, wallet_address=wallet_address
                )
        return True

    def get_transaction_record(self, wallet_address, signature):
        with closing(self._connect()) as connection:
            row = connection.execute(
                """SELECT raw_transaction_json, processing_status, updated_at
                   FROM transaction_records
                   WHERE wallet_address = ? AND signature = ?""",
                (wallet_address, signature),
            ).fetchone()
        if row is None:
            return None
        return {
            "raw_transaction": json.loads(row[0]) if row[0] is not None else None,
            "status": row[1],
            "updated_at": row[2],
        }

    def get_error_record(self, wallet_address, signature):
        with closing(self._connect()) as connection:
            row = connection.execute(
                """SELECT status, attempts, last_checked_at, error_stage,
                          error_code, error_message
                   FROM seen_signatures WHERE wallet_address = ? AND signature = ?""",
                (wallet_address, signature),
            ).fetchone()
        if row is None:
            return None
        return dict(zip(
            ("status", "attempts", "last_checked_at", "error_stage",
             "error_code", "error_message"),
            row,
        ))

    def get_pending_signatures(self, wallet_address, limit=1000):
        self._validate_wallet(wallet_address)

        if not isinstance(limit, int) or isinstance(limit, bool):
            raise ValueError("Limit must be an integer.")

        if limit < 1:
            raise ValueError("Limit must be at least 1.")

        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT signature
                FROM seen_signatures
                WHERE wallet_address = ?
                  AND status = 'pending'
                ORDER BY first_seen_at ASC
                LIMIT ?
                """,
                (wallet_address, limit),
            ).fetchall()

        return [row[0] for row in rows]


    def get_position(self, wallet_address):
        self._validate_wallet(wallet_address)
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT slot, signature, updated_at FROM wallet_positions WHERE wallet_address = ?",
                (wallet_address,),
            ).fetchone()
        if row is None:
            return None
        return {"slot": row[0], "signature": row[1], "updated_at": row[2]}

    def get_seen_signatures(self, wallet_address, limit=1000):
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise ValueError("Limit must be an integer.")

        if limit < 1:
            raise ValueError("Limit must be at least 1.")

        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT signature
                FROM seen_signatures
                WHERE wallet_address = ?
                ORDER BY first_seen_at DESC
                LIMIT ?
                """,
                (wallet_address, limit),
            ).fetchall()

        return [row[0] for row in rows]


if __name__ == "__main__":
    print("SignatureStore module loaded successfully.")
