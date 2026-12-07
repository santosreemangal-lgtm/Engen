
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from engine.signature_store import SignatureStore


class SignatureStoreTests(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        db_path = Path(self.temp_dir.name) / "test_signatures.db"
        self.store = SignatureStore(db_path=db_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_save_new_signature(self):
        saved = self.store.save("wallet_A", "sig_123")

        self.assertTrue(saved)
        self.assertTrue(self.store.has_seen("wallet_A", "sig_123"))

    def test_state_survives_a_full_python_process_restart(self):
        db_path = Path(self.temp_dir.name) / "process_restart.db"
        first_process = (
            "from engine.signature_store import SignatureStore; "
            "s=SignatureStore(db_path=r'" + str(db_path) + "'); "
            "s.save('wallet_restart', 'sig_persisted'); "
            "s.mark_processed('wallet_restart', 'sig_persisted')"
        )
        subprocess.run(
            [sys.executable, "-c", first_process],
            check=True,
            capture_output=True,
            text=True,
        )

        # A separate interpreter simulates the application process restarting.
        second_process = (
            "from engine.signature_store import SignatureStore; "
            "s=SignatureStore(db_path=r'" + str(db_path) + "'); "
            "assert s.has_seen('wallet_restart', 'sig_persisted'); "
            "assert s.get_status('wallet_restart', 'sig_persisted') == 'processed'; "
            "assert s.save('wallet_restart', 'sig_persisted') is False; "
            "print('restart-persistence-and-deduplication: PASS')"
        )
        result = subprocess.run(
            [sys.executable, "-c", second_process],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn("restart-persistence-and-deduplication: PASS", result.stdout)

    def test_duplicate_signature_is_not_saved_twice(self):
        first_save = self.store.save("wallet_A", "sig_123")
        second_save = self.store.save("wallet_A", "sig_123")

        self.assertTrue(first_save)
        self.assertFalse(second_save)

    def test_wallets_are_kept_separate(self):
        self.store.save("wallet_A", "sig_123")

        self.assertTrue(self.store.has_seen("wallet_A", "sig_123"))
        self.assertFalse(self.store.has_seen("wallet_B", "sig_123"))

    def test_save_many_counts_only_new_signatures(self):
        saved = self.store.save_many(
            "wallet_A",
            ["sig_1", "sig_2", "sig_1"],
        )

        self.assertEqual(saved, 2)
        self.assertEqual(
            set(self.store.get_seen_signatures("wallet_A")),
            {"sig_1", "sig_2"},
        )

    def test_invalid_limit_is_rejected(self):
        with self.assertRaises(ValueError):
            self.store.get_seen_signatures("wallet_A", limit=0)

    def test_empty_signature_is_rejected(self):
        with self.assertRaises(ValueError):
            self.store.save("wallet_A", "")

    def test_new_signature_starts_as_pending(self):
        self.store.save("wallet_A", "sig_pending")

        self.assertEqual(
            self.store.get_status("wallet_A", "sig_pending"),
            "pending",
        )

    def test_signature_can_be_marked_processed(self):
        self.store.save("wallet_A", "sig_processed")

        result = self.store.mark_processed(
            "wallet_A",
            "sig_processed",
        )

        self.assertTrue(result)
        self.assertEqual(
            self.store.get_status("wallet_A", "sig_processed"),
            "processed",
        )

    def test_pending_list_excludes_processed_signatures(self):
        self.store.save("wallet_A", "sig_pending")
        self.store.save("wallet_A", "sig_processed")

        self.store.mark_processed("wallet_A", "sig_processed")

        pending = self.store.get_pending_signatures("wallet_A")

        self.assertEqual(pending, ["sig_pending"])

    def test_failure_retries_are_bounded_and_reviewable(self):
        self.store.save("wallet_A", "sig_fail")
        for _ in range(4):
            result = self.store.record_failure(
                "wallet_A", "sig_fail", "rpc_fetch",
                "temporary_rpc_error", "provider temporarily unavailable",
            )
            self.assertEqual(result["status"], "pending")
        result = self.store.record_failure(
            "wallet_A", "sig_fail", "rpc_fetch",
            "temporary_rpc_error", "provider temporarily unavailable",
        )
        self.assertEqual(result, {"status": "needs_review", "attempts": 5})
        self.assertEqual(self.store.get_pending_signatures("wallet_A"), [])
        error = self.store.get_error_record("wallet_A", "sig_fail")
        self.assertEqual(error["error_stage"], "rpc_fetch")
        self.assertEqual(error["attempts"], 5)

    def test_transaction_record_is_idempotent_and_preserves_public_payload(self):
        payload = {"slot": 42, "meta": {"fee": 5000}}
        self.store.save_transaction_record(
            "wallet_A", "sig_public", payload, "observed"
        )
        self.store.save_transaction_record(
            "wallet_A", "sig_public", None, "incomplete"
        )
        record = self.store.get_transaction_record("wallet_A", "sig_public")
        self.assertEqual(record["raw_transaction"], payload)
        self.assertEqual(record["status"], "incomplete")

    def test_processed_slot_updates_wallet_position_monotonically(self):
        self.store.save("wallet_A", "sig_newer", slot=200)
        self.store.mark_processed("wallet_A", "sig_newer")
        self.store.save("wallet_A", "sig_older", slot=190)
        self.store.mark_processed("wallet_A", "sig_older")
        position = self.store.get_position("wallet_A")
        self.assertEqual(position["slot"], 200)
        self.assertEqual(position["signature"], "sig_newer")

    def test_legacy_database_migration_marks_existing_signatures_processed(
        self,
    ):
        legacy_db_path = (
            Path(self.temp_dir.name) / "legacy_signatures.db"
        )

        # Build a database using the previous schema, without a status column.
        connection = sqlite3.connect(legacy_db_path)

        try:
            connection.execute(
                """
                CREATE TABLE seen_signatures (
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
                CREATE TABLE wallet_baselines (
                    wallet_address TEXT PRIMARY KEY,
                    initialized_at TEXT NOT NULL
                        DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

            connection.execute(
                """
                INSERT INTO seen_signatures
                    (wallet_address, signature)
                VALUES (?, ?)
                """,
                ("wallet_A", "legacy_sig"),
            )

            connection.execute(
                """
                INSERT INTO wallet_baselines (wallet_address)
                VALUES (?)
                """,
                ("wallet_A",),
            )

            connection.commit()
        finally:
            connection.close()

        # Opening the legacy database should add the status column safely.
        migrated_store = SignatureStore(db_path=legacy_db_path)

        self.assertTrue(migrated_store.has_baseline("wallet_A"))
        self.assertTrue(migrated_store.has_seen("wallet_A", "legacy_sig"))
        self.assertEqual(
            migrated_store.get_status("wallet_A", "legacy_sig"),
            "processed",
        )
        self.assertEqual(
            migrated_store.get_pending_signatures("wallet_A"),
            [],
        )

        # Newly discovered signatures should still start as pending.
        migrated_store.save("wallet_A", "new_sig")

        self.assertEqual(
            migrated_store.get_status("wallet_A", "new_sig"),
            "pending",
        )
        self.assertEqual(
            migrated_store.get_pending_signatures("wallet_A"),
            ["new_sig"],
        )


class SourceHistoryCapTests(unittest.TestCase):
    """transaction_records payloads are capped per wallet (FIFO).

    The cap applies only to transaction_records; seen_signatures dedup
    must never be evicted.
    """

    LIMIT = 3

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "cap_signatures.db"
        self.store = SignatureStore(
            db_path=self.db_path, source_history_limit=self.LIMIT
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def _count(self, wallet="wallet_A"):
        connection = sqlite3.connect(self.db_path)
        try:
            return connection.execute(
                "SELECT COUNT(*) FROM transaction_records "
                "WHERE wallet_address = ?",
                (wallet,),
            ).fetchone()[0]
        finally:
            connection.close()

    def _save_records(self, store, wallet, signatures):
        for signature in signatures:
            store.save_transaction_record(
                wallet, signature, {"sig": signature}, "observed"
            )

    def test_default_limit_is_1000(self):
        from engine.signature_store import SOURCE_TX_HISTORY_LIMIT

        self.assertEqual(SOURCE_TX_HISTORY_LIMIT, 1000)
        default_store = SignatureStore(
            db_path=Path(self.temp_dir.name) / "default.db"
        )
        self.assertEqual(default_store.source_history_limit, 1000)

    def test_invalid_limit_is_rejected(self):
        for bad in (0, -1, 1.5, "3", True, None):
            with self.assertRaises(ValueError):
                SignatureStore(
                    db_path=Path(self.temp_dir.name) / "bad.db",
                    source_history_limit=bad,
                )

    def test_insert_beyond_limit_evicts_oldest_fifo(self):
        sigs = ["sig_1", "sig_2", "sig_3", "sig_4"]  # limit + 1
        self._save_records(self.store, "wallet_A", sigs)

        self.assertEqual(self._count(), self.LIMIT)
        self.assertIsNone(
            self.store.get_transaction_record("wallet_A", "sig_1")
        )
        for signature in sigs[1:]:
            record = self.store.get_transaction_record(
                "wallet_A", signature
            )
            self.assertIsNotNone(record)
            self.assertEqual(
                record["raw_transaction"], {"sig": signature}
            )

    def test_resave_existing_does_not_refresh_fifo_order(self):
        self._save_records(
            self.store, "wallet_A", ["sig_1", "sig_2", "sig_3"]
        )

        # Re-saving the oldest signature updates its payload in place:
        # no duplicate, count unchanged.
        self.store.save_transaction_record(
            "wallet_A", "sig_1", {"sig": "sig_1", "v": 2}, "processed"
        )
        self.assertEqual(self._count(), self.LIMIT)
        record = self.store.get_transaction_record("wallet_A", "sig_1")
        self.assertEqual(record["raw_transaction"], {"sig": "sig_1", "v": 2})
        self.assertEqual(record["status"], "processed")

        # Its FIFO position was NOT refreshed: the next new insert evicts
        # sig_1 (the oldest by first insertion), not sig_2.
        self._save_records(self.store, "wallet_A", ["sig_4"])
        self.assertEqual(self._count(), self.LIMIT)
        self.assertIsNone(
            self.store.get_transaction_record("wallet_A", "sig_1")
        )
        for signature in ("sig_2", "sig_3", "sig_4"):
            self.assertIsNotNone(
                self.store.get_transaction_record("wallet_A", signature)
            )

    def test_cap_is_per_wallet(self):
        self._save_records(
            self.store, "wallet_A", ["a1", "a2", "a3", "a4"]
        )
        self._save_records(self.store, "wallet_B", ["b1", "b2"])

        self.assertEqual(self._count("wallet_A"), self.LIMIT)
        self.assertEqual(self._count("wallet_B"), 2)
        self.assertIsNone(
            self.store.get_transaction_record("wallet_A", "a1")
        )
        for signature in ("b1", "b2"):
            self.assertIsNotNone(
                self.store.get_transaction_record("wallet_B", signature)
            )

    def test_dedup_survives_eviction(self):
        sigs = ["sig_1", "sig_2", "sig_3", "sig_4"]
        for signature in sigs:
            self.store.save("wallet_A", signature)
            self.store.save_transaction_record(
                "wallet_A", signature, {"sig": signature}, "observed"
            )

        # sig_1's payload was evicted...
        self.assertIsNone(
            self.store.get_transaction_record("wallet_A", "sig_1")
        )
        # ...but seen_signatures is untouched: it is still deduped and
        # cannot be re-copied / re-saved as new.
        self.assertTrue(self.store.has_seen("wallet_A", "sig_1"))
        self.assertEqual(
            self.store.get_status("wallet_A", "sig_1"), "pending"
        )
        self.assertFalse(self.store.save("wallet_A", "sig_1"))

    def test_startup_prune_of_preexisting_over_cap_database(self):
        db_path = Path(self.temp_dir.name) / "over_cap.db"
        big_store = SignatureStore(
            db_path=db_path, source_history_limit=10
        )
        self._save_records(
            big_store, "wallet_A",
            ["s1", "s2", "s3", "s4", "s5", "s6", "s7", "s8"],
        )
        connection = sqlite3.connect(db_path)
        try:
            count_before = connection.execute(
                "SELECT COUNT(*) FROM transaction_records"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(count_before, 8)

        # Reopening with a lower limit prunes at startup, keeping newest.
        reopened = SignatureStore(
            db_path=db_path, source_history_limit=self.LIMIT
        )
        connection = sqlite3.connect(db_path)
        try:
            count_after = connection.execute(
                "SELECT COUNT(*) FROM transaction_records"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(count_after, self.LIMIT)
        for signature in ("s1", "s2", "s3", "s4", "s5"):
            self.assertIsNone(
                reopened.get_transaction_record("wallet_A", signature)
            )
        for signature in ("s6", "s7", "s8"):
            self.assertIsNotNone(
                reopened.get_transaction_record("wallet_A", signature)
            )

    def _rows_and_counter(self, wallet="wallet_A"):
        connection = sqlite3.connect(self.db_path)
        try:
            rows = connection.execute(
                "SELECT signature, seq FROM transaction_records "
                "WHERE wallet_address = ? ORDER BY rowid",
                (wallet,),
            ).fetchall()
            counter = connection.execute(
                "SELECT value FROM signature_store_meta "
                "WHERE key = 'transaction_record_seq'"
            ).fetchone()[0]
        finally:
            connection.close()
        return rows, counter

    def _raw_insert(self, signature, seq, wallet="wallet_A"):
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute(
                "INSERT INTO transaction_records "
                "(wallet_address, signature, raw_transaction_json, "
                " processing_status, seq) "
                "VALUES (?, ?, ?, 'observed', ?)",
                (wallet, signature, '{"sig": "%s"}' % signature, seq),
            )
            connection.commit()
        finally:
            connection.close()

    def test_same_signature_two_stores_both_succeed_one_row_one_seq(self):
        # Concurrent-style: two store instances on one DB save the same
        # NEW signature. Under the old check-then-insert (existence
        # SELECT outside the write lock) the loser of that race raised
        # sqlite3.IntegrityError into the monitor loop. Now both must
        # return successfully: one inserts, the other idempotently
        # updates the payload.
        other_store = SignatureStore(
            db_path=self.db_path, source_history_limit=self.LIMIT
        )
        first = self.store.save_transaction_record(
            "wallet_A", "sig_shared", {"v": 1}, "observed"
        )
        second = other_store.save_transaction_record(
            "wallet_A", "sig_shared", {"v": 2}, "processed"
        )

        self.assertTrue(first)
        self.assertTrue(second)
        self.assertEqual(self._count(), 1)
        record = self.store.get_transaction_record("wallet_A", "sig_shared")
        self.assertEqual(record["raw_transaction"], {"v": 2})
        self.assertEqual(record["status"], "processed")

        # Exactly one seq was consumed: the single row holds it and the
        # persistent counter has not advanced past it (the second save
        # allocated nothing), so no seq can be handed out twice later.
        rows, counter = self._rows_and_counter()
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0][1])
        self.assertEqual(counter, rows[0][1])

        # Further inserts behave normally: seqs stay unique/increasing
        # and the shared row is evicted in FIFO order once over the cap.
        self._save_records(other_store, "wallet_A", ["sig_a", "sig_b"])
        self.assertEqual(self._count(), self.LIMIT)
        self._save_records(self.store, "wallet_A", ["sig_c"])
        self.assertEqual(self._count(), self.LIMIT)
        self.assertIsNone(
            self.store.get_transaction_record("wallet_A", "sig_shared")
        )
        rows, counter = self._rows_and_counter()
        seqs = [seq for _sig, seq in rows]
        self.assertEqual(len(seqs), len(set(seqs)))
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(counter, max(seqs))

    def test_duplicate_seq_rows_are_pruned_individually(self):
        # Mixed-version data: rows sharing one seq value. The old
        # value-based prune (seq NOT IN (...)) kept/evicted them as a
        # group and could not bring the wallet down to the cap.
        for signature in ("dup_1", "dup_2", "dup_3", "dup_4", "dup_5"):
            self._raw_insert(signature, seq=7)
        self.assertEqual(self._count(), 5)

        # Reopening triggers the startup prune.
        reopened = SignatureStore(
            db_path=self.db_path, source_history_limit=self.LIMIT
        )

        self.assertEqual(self._count(), self.LIMIT)
        # Newest by (seq, rowid) are retained: with all seqs equal the
        # last three inserted (highest rowids) survive.
        for signature in ("dup_1", "dup_2"):
            self.assertIsNone(
                reopened.get_transaction_record("wallet_A", signature)
            )
        for signature in ("dup_3", "dup_4", "dup_5"):
            self.assertIsNotNone(
                reopened.get_transaction_record("wallet_A", signature)
            )

    def test_null_seq_rows_are_pruned_by_rowid_on_save(self):
        # An old writer inserting NULL-seq rows AFTER this store was
        # opened (so the startup backfill never sees them). The old
        # prune never evicted them: NULL NOT IN (...) is UNKNOWN.
        for signature in ("null_1", "null_2", "null_3", "null_4", "null_5"):
            self._raw_insert(signature, seq=None)
        self.assertEqual(self._count(), 5)

        # A normal save (here an idempotent re-save of the newest NULL
        # row, which runs the insert-path prune) must evict by rowid.
        self.store.save_transaction_record(
            "wallet_A", "null_5", {"sig": "null_5", "v": 2}, "processed"
        )

        self.assertEqual(self._count(), self.LIMIT)
        for signature in ("null_1", "null_2"):
            self.assertIsNone(
                self.store.get_transaction_record("wallet_A", signature)
            )
        for signature in ("null_3", "null_4", "null_5"):
            self.assertIsNotNone(
                self.store.get_transaction_record("wallet_A", signature)
            )
        record = self.store.get_transaction_record("wallet_A", "null_5")
        self.assertEqual(record["raw_transaction"], {"sig": "null_5", "v": 2})
        self.assertEqual(record["status"], "processed")

    def test_cap_persists_across_reopen_and_seq_stays_monotonic(self):
        self._save_records(
            self.store, "wallet_A", ["sig_1", "sig_2", "sig_3", "sig_4"]
        )
        self.assertEqual(self._count(), self.LIMIT)

        reopened = SignatureStore(
            db_path=self.db_path, source_history_limit=self.LIMIT
        )
        self.assertEqual(self._count(), self.LIMIT)
        self.assertIsNone(
            reopened.get_transaction_record("wallet_A", "sig_1")
        )

        # A post-restart insert must get a higher seq than every retained
        # row: it evicts sig_2 (now oldest), never itself or a newer row.
        self._save_records(reopened, "wallet_A", ["sig_5"])
        self.assertEqual(self._count(), self.LIMIT)
        self.assertIsNone(
            reopened.get_transaction_record("wallet_A", "sig_2")
        )
        for signature in ("sig_3", "sig_4", "sig_5"):
            self.assertIsNotNone(
                reopened.get_transaction_record("wallet_A", signature)
            )


if __name__ == "__main__":
    unittest.main()
