import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from engine.paper_trader import PaperTrader
from engine.transaction_analysis import WRAPPED_SOL_MINT


class PaperTraderTests(unittest.TestCase):

    def make_result(self, side="BUY_CANDIDATE", signature="demo-signature"):
        asset_delta = "500" if side == "BUY_CANDIDATE" else "-250"
        quote_delta = "-1000000" if side == "BUY_CANDIDATE" else "500000"

        return {
            "signature": signature,
            "available": True,
            "status": "success",
            "trade_signal": {
                "classification": side,
                "asset_mints": ["TOKEN_A"],
                "quote_mints": ["USDC"],
            },
            "token_balance_changes": [
                {
                    "mint": "TOKEN_A",
                    "delta_amount": asset_delta,
                    "decimals": 2,
                },
                {
                    "mint": "USDC",
                    "delta_amount": quote_delta,
                    "decimals": 6,
                },
            ],
        }

    def test_buy_updates_virtual_balances(self):
        trader = PaperTrader({"USDC": 10})
        result = trader.process(self.make_result())

        self.assertEqual(result["status"], "PAPER_FILLED")
        self.assertEqual(
            trader.get_balances(),
            {"USDC": "9", "TOKEN_A": "5"},
        )

    def test_duplicate_signature_is_rejected(self):
        trader = PaperTrader({"USDC": 10})
        transaction = self.make_result()

        trader.process(transaction)
        result = trader.process(transaction)

        self.assertEqual(result["status"], "DUPLICATE")
        self.assertEqual(len(trader.trades), 1)

    def test_stale_second_instance_same_db_gets_duplicate_not_crash(self):
        # Regression: two instances constructed up front on one db_path
        # both have stale in-memory processed_signatures. The first fills
        # the signature; the second must get DUPLICATE (from the DB, the
        # authority), not an uncaught sqlite3.IntegrityError, and must
        # not apply the trade to its own balances/trades.
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "shared.db"
            first = PaperTrader({"USDC": 10}, db_path=db_path)
            second = PaperTrader({"USDC": 10}, db_path=db_path)
            transaction = self.make_result()

            self.assertEqual(second.get_balances(), {"USDC": "10"})
            self.assertEqual(len(second.trades), 0)

            filled = first.process(transaction)
            self.assertEqual(filled["status"], "PAPER_FILLED")

            duplicate = second.process(transaction)
            self.assertEqual(
                duplicate,
                {"status": "DUPLICATE", "signature": "demo-signature"},
            )
            # Second instance learned the signature but applied nothing.
            self.assertIn("demo-signature", second.processed_signatures)
            self.assertEqual(second.get_balances(), {"USDC": "10"})
            self.assertEqual(len(second.trades), 0)

            # A fresh instance sees exactly one trade, filled once.
            third = PaperTrader({"USDC": 999}, db_path=db_path)
            self.assertEqual(len(third.trades), 1)
            self.assertEqual(
                third.get_balances(), {"USDC": "9", "TOKEN_A": "5"}
            )

    def test_insufficient_quote_balance_is_rejected(self):
        trader = PaperTrader({"USDC": "0.25"})
        result = trader.process(self.make_result())

        self.assertEqual(result["status"], "REJECTED")
        self.assertEqual(
            trader.get_balances(),
            {"USDC": "0.25"},
        )

    def test_unknown_signal_is_skipped(self):
        trader = PaperTrader({"USDC": 10})
        transaction = self.make_result("UNKNOWN")
        result = trader.process(transaction)

        self.assertEqual(result["status"], "SKIPPED")
        self.assertEqual(
            trader.get_balances(),
            {"USDC": "10"},
        )

    def test_persistent_state_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "paper.db"

            trader = PaperTrader(
                {"USDC": 10},
                db_path=db_path,
            )
            transaction = self.make_result()

            result = trader.process(transaction)
            self.assertEqual(result["status"], "PAPER_FILLED")

            restarted = PaperTrader(
                {"USDC": 999},
                db_path=db_path,
            )

            self.assertEqual(
                restarted.get_balances(),
                {"USDC": "9", "TOKEN_A": "5"},
            )
            self.assertEqual(len(restarted.trades), 1)

            duplicate = restarted.process(transaction)
            self.assertEqual(duplicate["status"], "DUPLICATE")
            self.assertEqual(len(restarted.trades), 1)

    def test_paper_ledger_survives_full_python_process_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "paper_process_restart.db"
            db_literal = repr(str(db_path))

            first_process = (
                "from engine.paper_trader import PaperTrader; "
                "t=PaperTrader({'USDC': '10'}, db_path=" + repr(str(db_path)) + "); "
                "r=t.process({"
                "'signature':'process-restart-signature',"
                "'available':True,'status':'success',"
                "'trade_signal':{'classification':'BUY_CANDIDATE',"
                "'asset_mints':['TOKEN_A'],'quote_mints':['USDC']},"
                "'token_balance_changes':["
                "{'mint':'TOKEN_A','delta_amount':'500','decimals':2},"
                "{'mint':'USDC','delta_amount':'-1000000','decimals':6}]"
                "}); "
                "assert r['status']=='PAPER_FILLED', r"
            )
            subprocess.run(
                [sys.executable, "-c", first_process],
                check=True,
                capture_output=True,
                text=True,
            )

            second_process = (
                "from engine.paper_trader import PaperTrader; "
                "t=PaperTrader({'USDC':'999'}, db_path=" + repr(str(db_path)) + "); "
                "assert t.get_balances()=={'USDC':'9','TOKEN_A':'5'}, t.get_balances(); "
                "assert len(t.trades)==1, t.trades; "
                "r=t.process({"
                "'signature':'process-restart-signature',"
                "'available':True,'status':'success',"
                "'trade_signal':{'classification':'BUY_CANDIDATE',"
                "'asset_mints':['TOKEN_A'],'quote_mints':['USDC']},"
                "'token_balance_changes':["
                "{'mint':'TOKEN_A','delta_amount':'500','decimals':2},"
                "{'mint':'USDC','delta_amount':'-1000000','decimals':6}]"
                "}); "
                "assert r['status']=='DUPLICATE', r; "
                "assert len(t.trades)==1, t.trades; "
                "print('paper-ledger-process-restart: PASS')"
            )
            result = subprocess.run(
                [sys.executable, "-c", second_process],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("paper-ledger-process-restart: PASS", result.stdout)

    def test_profile_max_position_percentage_rejects_oversized_buy(self):
        trader = PaperTrader({"USDC": 10}, max_position_pct=5)
        result = trader.process(self.make_result())

        self.assertEqual(result["status"], "REJECTED")
        self.assertIn("maximum position percentage", result["reason"])
        self.assertEqual(trader.get_balances(), {"USDC": "10"})
        self.assertEqual(trader.trades, [])

    def test_profile_max_open_positions_rejects_new_asset(self):
        trader = PaperTrader(
            {"USDC": 10, "TOKEN_B": 1},
            max_open_positions=1,
        )
        result = trader.process(self.make_result())

        self.assertEqual(result["status"], "REJECTED")
        self.assertIn("maximum open paper positions", result["reason"])
        self.assertEqual(trader.get_balances(), {"USDC": "10", "TOKEN_B": "1"})

    def test_profile_risk_limits_are_validated(self):
        for value in (0, -1, 100.1, "nan", "invalid"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    PaperTrader({"USDC": 10}, max_position_pct=value)
        for value in (0, -1, 101, True, 1.5):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    PaperTrader({"USDC": 10}, max_open_positions=value)

    def test_usdt_persistence_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            usdt = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
            db_path = Path(directory) / "usdt-paper.db"

            trader = PaperTrader(
                {usdt: "100"},
                db_path=db_path,
            )
            transaction = self.make_result()

            transaction["trade_signal"]["quote_mints"] = [usdt]
            transaction["token_balance_changes"][1]["mint"] = usdt

            result = trader.process(transaction)
            self.assertEqual(result["status"], "PAPER_FILLED")

            restarted = PaperTrader(
                {usdt: "999"},
                db_path=db_path,
            )

            self.assertEqual(
                restarted.get_balances(),
                {usdt: "99", "TOKEN_A": "5"},
            )
            self.assertEqual(len(restarted.trades), 1)

            duplicate = restarted.process(transaction)
            self.assertEqual(duplicate["status"], "DUPLICATE")
            self.assertEqual(len(restarted.trades), 1)

    def test_native_sol_quote_updates_virtual_balances_and_persists(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "native-sol-paper.db"

            trader = PaperTrader(
                {WRAPPED_SOL_MINT: "1"},
                db_path=db_path,
            )

            transaction = {
                "signature": "native-sol-buy-signature",
                "available": True,
                "status": "success",
                "trade_signal": {
                    "classification": "BUY_CANDIDATE",
                    "asset_mints": ["TOKEN_A"],
                    "quote_mints": [WRAPPED_SOL_MINT],
                },
                "token_balance_changes": [
                    {
                        "mint": "TOKEN_A",
                        "delta_amount": "12851247",
                        "decimals": 6,
                        "owner": "WALLET_A",
                    },
                    {
                        "mint": WRAPPED_SOL_MINT,
                        "delta_amount": "-200000000",
                        "decimals": 9,
                        "owner": "WALLET_A",
                        "source": "native_sol",
                        "fee_adjusted": True,
                    },
                ],
            }

            result = trader.process(transaction)

            self.assertEqual(result["status"], "PAPER_FILLED")
            self.assertEqual(result["side"], "BUY")
            self.assertEqual(result["quote_amount"], "0.2")
            self.assertEqual(
                trader.get_balances(),
                {
                    WRAPPED_SOL_MINT: "0.8",
                    "TOKEN_A": "12.851247",
                },
            )
            self.assertEqual(len(trader.trades), 1)

            # Restarting must restore balances instead of resetting to 999.
            restarted = PaperTrader(
                {WRAPPED_SOL_MINT: "999"},
                db_path=db_path,
            )

            self.assertEqual(
                restarted.get_balances(),
                {
                    WRAPPED_SOL_MINT: "0.8",
                    "TOKEN_A": "12.851247",
                },
            )
            self.assertEqual(len(restarted.trades), 1)

            duplicate = restarted.process(transaction)
            self.assertEqual(duplicate["status"], "DUPLICATE")
            self.assertEqual(len(restarted.trades), 1)


    # --- Paper history cap (latest 100, FIFO) ---

    @staticmethod
    def stored_signatures(db_path):
        with closing(sqlite3.connect(db_path)) as connection:
            rows = connection.execute(
                "SELECT signature FROM paper_trades ORDER BY id"
            ).fetchall()
        return [row[0] for row in rows]

    def run_buys(self, trader, signatures):
        for signature in signatures:
            result = trader.process(self.make_result(signature=signature))
            self.assertEqual(result["status"], "PAPER_FILLED", result)

    def test_history_cap_evicts_oldest_trade_fifo(self):
        limit = 3
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "cap.db"
            trader = PaperTrader(
                {"USDC": 100}, db_path=db_path, paper_history_limit=limit
            )
            signatures = [f"cap-sig-{i}" for i in range(limit + 1)]
            self.run_buys(trader, signatures)

            stored = self.stored_signatures(db_path)
            self.assertEqual(len(stored), limit)
            self.assertNotIn(signatures[0], stored)
            self.assertEqual(stored, signatures[1:])
            # In-memory history mirrors storage; dedup keeps all.
            self.assertEqual(
                [t["signature"] for t in trader.trades], signatures[1:]
            )
            self.assertEqual(trader.processed_signatures, set(signatures))

    def test_balances_after_eviction_match_no_eviction(self):
        signatures = [f"balance-sig-{i}" for i in range(6)]
        with tempfile.TemporaryDirectory() as directory:
            capped = PaperTrader(
                {"USDC": 100},
                db_path=Path(directory) / "capped.db",
                paper_history_limit=2,
            )
            uncapped = PaperTrader(
                {"USDC": 100},
                db_path=Path(directory) / "uncapped.db",
                paper_history_limit=1000,
            )
            self.run_buys(capped, signatures)
            self.run_buys(uncapped, signatures)

            self.assertEqual(capped.get_balances(), uncapped.get_balances())
            # 6 buys x 1 USDC each, 5 TOKEN_A each.
            self.assertEqual(
                capped.get_balances(), {"USDC": "94", "TOKEN_A": "30"}
            )
            self.assertEqual(len(self.stored_signatures(
                Path(directory) / "capped.db")), 2)
            self.assertEqual(len(self.stored_signatures(
                Path(directory) / "uncapped.db")), 6)

    def test_restart_evicted_signature_still_duplicate(self):
        limit = 3
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "restart-evicted.db"
            trader = PaperTrader(
                {"USDC": 100}, db_path=db_path, paper_history_limit=limit
            )
            signatures = [f"evicted-sig-{i}" for i in range(limit + 1)]
            self.run_buys(trader, signatures)
            self.assertNotIn(signatures[0], self.stored_signatures(db_path))
            balances_before = trader.get_balances()

            restarted = PaperTrader(
                {"USDC": 999}, db_path=db_path, paper_history_limit=limit
            )
            self.assertEqual(restarted.get_balances(), balances_before)
            self.assertEqual(len(restarted.trades), limit)

            duplicate = restarted.process(
                self.make_result(signature=signatures[0])
            )
            self.assertEqual(duplicate["status"], "DUPLICATE")
            self.assertEqual(restarted.get_balances(), balances_before)
            self.assertEqual(len(restarted.trades), limit)
            self.assertEqual(
                self.stored_signatures(db_path), signatures[1:]
            )

    def test_restart_retained_signature_still_duplicate(self):
        limit = 3
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "restart-retained.db"
            trader = PaperTrader(
                {"USDC": 100}, db_path=db_path, paper_history_limit=limit
            )
            signatures = [f"retained-sig-{i}" for i in range(limit + 1)]
            self.run_buys(trader, signatures)
            balances_before = trader.get_balances()

            restarted = PaperTrader(
                {"USDC": 999}, db_path=db_path, paper_history_limit=limit
            )
            retained = signatures[-1]
            self.assertIn(retained, self.stored_signatures(db_path))
            duplicate = restarted.process(
                self.make_result(signature=retained)
            )
            self.assertEqual(duplicate["status"], "DUPLICATE")
            self.assertEqual(restarted.get_balances(), balances_before)
            self.assertEqual(len(restarted.trades), limit)

    def test_startup_prunes_pre_seeded_over_cap_db(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "preseeded.db"
            # Seed an over-cap DB using a high limit.
            seeder = PaperTrader(
                {"USDC": 100}, db_path=db_path, paper_history_limit=1000
            )
            signatures = [f"seed-sig-{i}" for i in range(5)]
            self.run_buys(seeder, signatures)
            self.assertEqual(len(self.stored_signatures(db_path)), 5)
            balances_before = seeder.get_balances()

            # Restarting with a smaller limit prunes on startup.
            restarted = PaperTrader(
                {"USDC": 999}, db_path=db_path, paper_history_limit=3
            )
            self.assertEqual(self.stored_signatures(db_path), signatures[2:])
            self.assertEqual(
                [t["signature"] for t in restarted.trades], signatures[2:]
            )
            # Balances unaffected by pruning, dedup retained for evicted.
            self.assertEqual(restarted.get_balances(), balances_before)
            duplicate = restarted.process(
                self.make_result(signature=signatures[0])
            )
            self.assertEqual(duplicate["status"], "DUPLICATE")
            self.assertEqual(restarted.get_balances(), balances_before)


if __name__ == "__main__":
    unittest.main()