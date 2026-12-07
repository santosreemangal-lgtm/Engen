"""Dashboard bounded-history regression tests (E6 follow-up).

The simulator caps stored demo history at 100 fills (FIFO), folding
evicted fills into a persisted PnL checkpoint. The dashboard must serve
that same bounded window: fills sliced to the same order_ids as the
served orders, never more than the limit of either, and realised PnL
computed from the full retained set plus the checkpoint — never from
the sliced payload alone and never by re-expanding stored history.
"""
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from dashboard import server as dashboard_server
from engine.pnl import MarketPrice
from engine.paper_simulator import PaperSimulator
from engine.profile_store import ProfileStore


NOW = "2026-10-26T12:00:00Z"
MINT = "TOKEN_A"
FILLER = "TOKEN_B"
QUOTE = "USD"
PUBLIC_WALLET = "11111111111111111111111111111111"


def price(mint, value):
    return MarketPrice(
        mint, Decimal(value), "USD", "test-price-feed", NOW,
        liquidity_usd=Decimal("50000"), liquidity_source="test-liquidity-feed",
        liquidity_observed_at=NOW,
    )


def execute(simulator, signal, side, mint, quantity, value):
    order = simulator.create_order(signal, side, mint, quantity, QUOTE, created_at=NOW)
    result = simulator.execute_order(
        order["order_id"], price(mint, value), now=NOW,
        slippage_bps=0, fee_bps=0, network_cost="0")
    assert result["status"] == "FILLED", result
    return result


class DashboardGlobalHistorySlicingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original_db = dashboard_server.PAPER_SIMULATOR_DB

    def tearDown(self):
        dashboard_server.PAPER_SIMULATOR_DB = self.original_db
        self.temp.cleanup()

    def test_checkpoint_pnl_survives_dashboard_slicing(self):
        """A retained SELL whose BUY was evicted must still report the
        checkpoint-based realised PnL the simulator itself reports."""
        db_path = Path(self.temp.name) / "paper_simulator.db"
        simulator = PaperSimulator(
            initial_balances={"USD": "100000"}, db_path=db_path,
            max_history_entries=5)
        execute(simulator, "buy-1", "BUY", MINT, "10", "10")
        execute(simulator, "buy-2", "BUY", MINT, "10", "10")
        for index in range(6):
            execute(simulator, "filler-%d" % index, "BUY", FILLER, "1", "1")
        # Both MINT BUYs are now evicted into the PnL checkpoint
        # (position 20, cost basis 200); this SELL is retained.
        execute(simulator, "sell-1", "SELL", MINT, "10", "15")
        expected = simulator.pnl_summary()["realized_by_mint"]
        self.assertEqual(expected[MINT]["pnl"], "50")
        self.assertEqual(expected[MINT]["status"], "calculated")

        dashboard_server.PAPER_SIMULATOR_DB = db_path
        report = dashboard_server.load_paper_simulation_report()

        self.assertEqual(report["history_limit"], 100)
        self.assertLessEqual(len(report["fills"]), 5)
        self.assertEqual(len(report["fills"]), len(simulator.fills))
        served_order_ids = {order["order_id"] for order in report["orders"]}
        for fill in report["fills"]:
            self.assertIn(fill["order_id"], served_order_ids)
        # The dashboard must not recompute PnL from the retained fills
        # alone: that would mark this SELL unknown-basis (its BUY is in
        # the checkpoint) and drop the realised PnL to None.
        self.assertEqual(report["pnl"]["realized_by_mint"], expected)

    def test_legacy_uncapped_database_is_bounded_and_aligned(self):
        """A pre-cap database with 150 stored fills serves at most 100
        orders, fills only for served orders, and PnL from the full
        stored set (no checkpoint exists to summarise it)."""
        db_path = Path(self.temp.name) / "legacy.db"
        with sqlite3.connect(str(db_path)) as db:
            db.execute("CREATE TABLE simulator_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("CREATE TABLE simulator_balances(mint TEXT PRIMARY KEY, amount TEXT NOT NULL)")
            db.execute("""CREATE TABLE simulated_orders(
                order_id TEXT PRIMARY KEY, signal_id TEXT NOT NULL UNIQUE,
                side TEXT NOT NULL, asset_mint TEXT NOT NULL, quantity TEXT NOT NULL,
                quote_mint TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
                created_at TEXT NOT NULL, details_json TEXT NOT NULL)""")
            db.execute("""CREATE TABLE simulated_fills(
                fill_id TEXT PRIMARY KEY, order_id TEXT NOT NULL UNIQUE,
                asset_mint TEXT NOT NULL, quantity TEXT NOT NULL,
                reference_price TEXT NOT NULL, execution_price TEXT NOT NULL,
                gross_quote TEXT NOT NULL, fee TEXT NOT NULL, network_cost TEXT NOT NULL,
                net_quote TEXT NOT NULL, currency TEXT NOT NULL, price_source TEXT NOT NULL,
                price_timestamp TEXT NOT NULL, price_age_seconds INTEGER NOT NULL,
                slippage_bps INTEGER NOT NULL, created_at TEXT NOT NULL)""")
            db.execute("INSERT INTO simulator_balances VALUES('USD','100000')")

            def stamp(index):
                return "2026-10-26T12:%02d:%02dZ" % (index // 60, index % 60)

            def add_order(index, side, mint, quantity, value, status="FILLED"):
                order_id = "order-%d" % index
                db.execute(
                    "INSERT INTO simulated_orders VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (order_id, "signal-%d" % index, side, mint, quantity, QUOTE,
                     status, None, stamp(index), "{}"))
                if status == "FILLED":
                    db.execute(
                        "INSERT INTO simulated_fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        ("fill-%d" % index, order_id, mint, quantity, value, value,
                         "0", "0", "0", "0", "USD", "test", stamp(index), 0, 0,
                         stamp(index)))
                return order_id

            # An early BUY/SELL pair (realised +50) that falls outside
            # the served window, then filler BUYs, then the newest 30
            # orders are REJECTED (no fills): the served order window and
            # the newest fills no longer coincide.
            add_order(0, "BUY", MINT, "10", "10")
            add_order(1, "SELL", MINT, "10", "15")
            for index in range(2, 150):
                add_order(index, "BUY", FILLER, "1", "1")
            for index in range(150, 180):
                add_order(index, "BUY", MINT, "1", "1", status="REJECTED")
            db.commit()

        dashboard_server.PAPER_SIMULATOR_DB = db_path
        report = dashboard_server.load_paper_simulation_report()

        self.assertEqual(report["history_limit"], 100)
        self.assertEqual(len(report["orders"]), 100)
        served_order_ids = {order["order_id"] for order in report["orders"]}
        # 30 of the served orders are REJECTED, so only 70 served fills.
        self.assertEqual(len(report["fills"]), 70)
        for fill in report["fills"]:
            self.assertIn(fill["order_id"], served_order_ids)
        # PnL still reflects the full stored history, including the
        # BUY/SELL pair that aged out of the served window.
        self.assertEqual(report["pnl"]["realized_by_mint"][MINT]["pnl"], "50")
        self.assertEqual(report["pnl"]["realized_by_mint"][MINT]["status"], "calculated")

    def test_legacy_late_fill_for_unserved_order_does_not_evict_served_fill(self):
        """A late fill (highest fill rowid) belonging to an order outside
        the served window must not consume a slot in the fills window:
        every served FILLED order keeps its fill row."""
        db_path = Path(self.temp.name) / "legacy-late-fill.db"
        with sqlite3.connect(str(db_path)) as db:
            db.execute("CREATE TABLE simulator_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("CREATE TABLE simulator_balances(mint TEXT PRIMARY KEY, amount TEXT NOT NULL)")
            db.execute("""CREATE TABLE simulated_orders(
                order_id TEXT PRIMARY KEY, signal_id TEXT NOT NULL UNIQUE,
                side TEXT NOT NULL, asset_mint TEXT NOT NULL, quantity TEXT NOT NULL,
                quote_mint TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
                created_at TEXT NOT NULL, details_json TEXT NOT NULL)""")
            db.execute("""CREATE TABLE simulated_fills(
                fill_id TEXT PRIMARY KEY, order_id TEXT NOT NULL UNIQUE,
                asset_mint TEXT NOT NULL, quantity TEXT NOT NULL,
                reference_price TEXT NOT NULL, execution_price TEXT NOT NULL,
                gross_quote TEXT NOT NULL, fee TEXT NOT NULL, network_cost TEXT NOT NULL,
                net_quote TEXT NOT NULL, currency TEXT NOT NULL, price_source TEXT NOT NULL,
                price_timestamp TEXT NOT NULL, price_age_seconds INTEGER NOT NULL,
                slippage_bps INTEGER NOT NULL, created_at TEXT NOT NULL)""")
            db.execute("INSERT INTO simulator_balances VALUES('USD','100000')")

            def stamp(index):
                return "2026-10-26T12:%02d:%02dZ" % (index // 60, index % 60)

            def add_fill(index):
                db.execute(
                    "INSERT INTO simulated_fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("fill-%d" % index, "order-%d" % index, FILLER, "1", "1", "1",
                     "0", "0", "0", "0", "USD", "test", stamp(index), 0, 0,
                     stamp(index)))

            # 101 orders: order-0 falls outside the latest-100 served
            # window (orders 1..100 are served), each with its own fill.
            for index in range(101):
                db.execute(
                    "INSERT INTO simulated_orders VALUES(?,?,?,?,?,?,?,?,?,?)",
                    ("order-%d" % index, "signal-%d" % index, "BUY", FILLER, "1",
                     QUOTE, "FILLED", None, stamp(index), "{}"))
            for index in range(1, 101):
                add_fill(index)
            # The fill for the unserved order-0 arrives late, so it has
            # the highest fill rowid of all.
            add_fill(0)
            db.commit()

        dashboard_server.PAPER_SIMULATOR_DB = db_path
        report = dashboard_server.load_paper_simulation_report()

        self.assertEqual(report["history_limit"], 100)
        self.assertEqual(len(report["orders"]), 100)
        served_order_ids = {order["order_id"] for order in report["orders"]}
        self.assertNotIn("order-0", served_order_ids)
        # Pre-fix the late fill took a slot in the newest-100 fills
        # window, so served order-1 appeared without its fill (99 fills).
        self.assertEqual(len(report["fills"]), 100)
        self.assertEqual({fill["order_id"] for fill in report["fills"]},
                         served_order_ids)
        # Newest-first presentation is preserved.
        self.assertEqual(report["fills"][0]["fill_id"], "fill-100")
        self.assertEqual(report["fills"][-1]["fill_id"], "fill-1")


class DashboardProfileHistorySlicingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original_db = dashboard_server.PROFILE_STORE_DB
        self.original_profile_data_dir = dashboard_server.PROFILE_DATA_DIR
        self.db_path = Path(self.temp.name) / "profiles.db"
        dashboard_server.PROFILE_STORE_DB = self.db_path
        dashboard_server.PROFILE_DATA_DIR = Path(self.temp.name) / "profile-data"
        self.store = ProfileStore(self.db_path)
        self.profile_id = self.store.create_profile(
            "Slicing test profile", settings={"risk_mode": "paper"})
        self.store.associate_source_wallet(self.profile_id, PUBLIC_WALLET)

    def tearDown(self):
        dashboard_server.PROFILE_STORE_DB = self.original_db
        dashboard_server.PROFILE_DATA_DIR = self.original_profile_data_dir
        dashboard_server.profile_paper_simulators.pop(self.profile_id, None)
        dashboard_server.profile_monitor_services.pop(self.profile_id, None)
        self.temp.cleanup()

    def test_profile_fills_sliced_to_served_orders(self):
        """Legacy trades newer than every simulator order push the
        simulator orders out of the bounded window; their fills must
        not be served either."""
        dashboard_server.set_profile_virtual_balance(self.profile_id, "100000")
        simulator = dashboard_server.get_profile_paper_simulator(self.profile_id)
        for index in range(3):
            execute(simulator, "sim-%d" % index, "BUY", MINT, "1", "1")

        # 120 legacy paper trades, all newer than the simulator orders.
        dashboard_server.initialize_profile_paper_ledger(self.profile_id)
        path = dashboard_server.profile_paper_db_path(self.profile_id)
        with sqlite3.connect(str(path)) as db:
            for index in range(120):
                db.execute(
                    "INSERT INTO paper_trades(signature,side,asset_mint,asset_amount,"
                    "quote_mint,quote_amount,status,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    ("legacy-%d" % index, "BUY", FILLER, "1", "USD", "1", "FILLED",
                     "2027-01-01T00:%02d:%02dZ" % (index // 60, index % 60)))
            db.commit()

        with patch.object(dashboard_server, "fetch_market_price", return_value=None):
            report = dashboard_server.load_profile_paper_simulation_report(self.profile_id)

        self.assertEqual(report["history_limit"], 100)
        self.assertEqual(len(report["orders"]), 100)
        served_order_ids = {order["order_id"] for order in report["orders"]}
        self.assertTrue(all(order_id.startswith("legacy-paper-")
                            for order_id in served_order_ids))
        # Pre-fix the 3 simulator fills were served even though none of
        # their orders were; now fills follow the served orders.
        self.assertEqual(report["fills"], [])


class BoundedPaperHistoryHelperTests(unittest.TestCase):
    def test_slice_aligns_fills_to_orders_and_caps_both(self):
        orders = [{"order_id": "o-%d" % i} for i in range(150)]
        fills = [{"order_id": "o-%d" % i} for i in range(150)]
        bounded_orders, bounded_fills = dashboard_server._bounded_paper_history(orders, fills)
        self.assertEqual(len(bounded_orders), 100)
        self.assertEqual(len(bounded_fills), 100)
        self.assertEqual({f["order_id"] for f in bounded_fills},
                         {o["order_id"] for o in bounded_orders})


if __name__ == "__main__":
    unittest.main()
