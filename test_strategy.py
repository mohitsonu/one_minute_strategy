from datetime import datetime
from contextlib import redirect_stdout
import csv
import io
import json
from dataclasses import asdict, replace
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from auto_runner import _launch_window
from live_trade_log import write_live_trade_csv
from paper_broker import PaperBroker
from paper_trade_log import paper_trade_rows, reconcile_saved_paper_csvs, write_paper_trade_csv
from run_strategy import _append_trade_csv, _wait_for_prepare_window, main as run_strategy_main
from shoonya_broker import ShoonyaBroker
from strategy import (
    IST,
    OptionContract,
    OrderSnapshot,
    OpeningStraddleStrategy,
    SafetyError,
    StateStore,
    StrategyConfig,
    buy_limit_price,
    nearest_atm,
    profit_scaled_add_lots,
    sell_limit_price,
    stop_prices,
    quantity_for_budget,
)
from trusted_clock import TrustedClock


class ClockSchedulingTests(unittest.TestCase):
    def test_network_clock_keeps_time_when_windows_clock_changes(self):
        ticks = [100.0]
        network_time = datetime(2026, 11, 27, 9, 14, 50, tzinfo=IST)
        reading = SimpleNamespace(
            timestamp=network_time.timestamp(), offset_seconds=130.0, source="NTP test"
        )
        clock = TrustedClock(".", source=lambda: reading, monotonic=lambda: ticks[0])
        clock.sync()
        ticks[0] += 10.0
        self.assertEqual(clock.now(), datetime(2026, 11, 27, 9, 15, tzinfo=IST))
        self.assertIn("NTP test", clock.description)

    def test_prepare_wait_uses_trusted_time(self):
        with tempfile.TemporaryDirectory() as directory:
            config = replace(_config(Path(directory)), prepare_seconds_before_entry=300)
            ticks = [0.0]
            network_time = datetime(2026, 11, 27, 9, 9, tzinfo=IST)
            reading = SimpleNamespace(
                timestamp=network_time.timestamp(), offset_seconds=130.0, source="NTP test"
            )
            clock = TrustedClock(".", source=lambda: reading, monotonic=lambda: ticks[0])
            clock.sync()

            def sleep(seconds):
                ticks[0] += seconds

            _wait_for_prepare_window(config, clock, sleep=sleep, monotonic=lambda: ticks[0])
            self.assertEqual(clock.now(), datetime(2026, 11, 27, 9, 10, 10, tzinfo=IST))

    def test_auto_launcher_opens_only_before_entry_on_weekdays(self):
        with tempfile.TemporaryDirectory() as directory:
            config = replace(_config(Path(directory)), prepare_seconds_before_entry=300)
            self.assertEqual(
                _launch_window(datetime(2026, 11, 27, 9, 10, 10, tzinfo=IST), config)[0],
                True,
            )
            self.assertEqual(
                _launch_window(datetime(2026, 11, 27, 9, 15, 10, tzinfo=IST), config)[0],
                False,
            )
            self.assertEqual(
                _launch_window(datetime(2026, 11, 28, 9, 12, tzinfo=IST), config)[0],
                False,
            )


class PricingTests(unittest.TestCase):
    def test_nearest_atm_uses_half_up(self):
        self.assertEqual(nearest_atm(22025, 50), 22050)
        self.assertEqual(nearest_atm(22024.9, 50), 22000)
        self.assertEqual(nearest_atm(48150, 100), 48200)

    def test_market_limits_and_stop_round_safely(self):
        quote = {"lp": "100", "sp1": "100.05", "bp1": "99.95", "uc": "120", "lc": "80"}
        self.assertEqual(buy_limit_price(quote, 0.05, 1), 101.1)
        self.assertEqual(sell_limit_price(quote, 0.05, 1), 98.95)
        trigger, limit_price = stop_prices(100.03, 0.05, 4, 1)
        self.assertEqual(trigger, 96.05)
        self.assertEqual(limit_price, 95.05)
        self.assertLess((100.03 - trigger) / 100.03, 0.04)

    def test_one_lakh_budget_rounds_down_to_whole_lots(self):
        quantity = quantity_for_budget(100_000, 105, 65)
        self.assertEqual(quantity, 910)
        self.assertLessEqual(quantity * 105, 100_000)
        self.assertGreater((quantity + 65) * 105, 100_000)


class ConfigurationTests(unittest.TestCase):
    def test_broker_project_is_relative_to_config_and_supports_env_override(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_dir = root / "strategy"
            config_dir.mkdir()
            raw = json.loads(Path("strategy_config.json").read_text(encoding="utf-8"))
            raw["broker_project"] = "../broker"
            config_path = config_dir / "strategy_config.json"
            config_path.write_text(json.dumps(raw), encoding="utf-8")
            config = StrategyConfig.load(config_path)
            self.assertEqual(config.broker_project, (root / "broker").resolve())

            override = root / "custom-broker"
            with patch.dict(
                "strategy.os.environ", {"SHOONYA_PROJECT_DIR": str(override)}
            ):
                config = StrategyConfig.load(config_path)
            self.assertEqual(config.broker_project, override.resolve())


class BrokerPayloadTests(unittest.TestCase):
    def test_place_order_uses_current_limit_ioc_and_algo_fields(self):
        class Client:
            user_id = "USER1"
            account_id = "USER1"

            def __init__(self):
                self.calls = []

            def _post(self, route, payload):
                self.calls.append((route, payload))
                return {"stat": "Ok", "norenordno": "12345"}

        client = Client()
        broker = ShoonyaBroker(client, "ALGO-1")
        contract = OptionContract(
            "NFO", "101", "NIFTY26NOV26C26000", "CE", 26000, "26NOV26", 75, 0.05
        )
        order_no = broker.place_order(
            contract=contract,
            side="B",
            quantity=75,
            product_type="I",
            price_type="LMT",
            price=101.1,
            trigger_price=None,
            retention="IOC",
            remark="O915261124CEE",
        )
        self.assertEqual(order_no, "12345")
        route, payload = client.calls[0]
        self.assertEqual(route, "PlaceOrder")
        self.assertEqual(payload["prctyp"], "LMT")
        self.assertEqual(payload["ret"], "IOC")
        self.assertEqual(payload["ordersource"], "API")
        self.assertEqual(payload["algo_id"], "ALGO-1")
        self.assertEqual(payload["qty"], "75")

    def test_trade_book_reads_individual_fills_without_placing_orders(self):
        class Client:
            user_id = "USER1"
            account_id = "USER1"
            response = [{"stat": "Ok", "norenordno": "100", "flid": "1", "flqty": "65"}]

            def _post(self, route, payload):
                self.last_call = (route, payload)
                return self.response

        client = Client()
        broker = ShoonyaBroker(client, "")
        self.assertEqual(broker.trade_book(), client.response)
        self.assertEqual(client.last_call, ("TradeBook", {"uid": "USER1", "actid": "USER1"}))
        client.response = {"stat": "Not_Ok", "emsg": "No Data"}
        self.assertEqual(broker.trade_book(), [])
        client.response = {"stat": "Not_Ok", "emsg": "Session Expired"}
        with self.assertRaisesRegex(SafetyError, "Trade Book failed"):
            broker.trade_book()

    def test_quote_retries_previous_segment_response(self):
        class Client:
            user_id = "USER1"

            def __init__(self):
                self.calls = 0

            def _post(self, route, payload):
                self.calls += 1
                if self.calls == 1:
                    return {
                        "stat": "Ok", "exch": "NSE", "token": "26000",
                        "tsym": "Nifty 50", "lp": "25600",
                    }
                return {
                    "stat": "Ok", "exch": "NFO", "token": "101",
                    "tsym": "NIFTY26NOV26C26000", "lp": "100",
                    "bp1": "99.95", "sp1": "100.05",
                }

        client = Client()
        broker = ShoonyaBroker(client, "")
        broker._quote_interval_seconds = 0
        contract = OptionContract(
            "NFO", "101", "NIFTY26NOV26C26000", "CE", 26000, "26NOV26", 75, 0.05
        )
        with patch("shoonya_broker.time.sleep"):
            quote = broker.quote(contract)
        self.assertEqual(quote["token"], "101")
        self.assertEqual(client.calls, 2)


class PaperBrokerTests(unittest.TestCase):
    def test_two_lot_paper_orders_use_visible_depth_and_exact_trade_value(self):
        contract = OptionContract(
            "NFO", "101", "NIFTY27NOV26C25800", "CE", 25800, "27NOV26", 65, 0.05
        )

        class MarketData:
            def quote(self, requested):
                return {
                    "lp": "100", "sp1": "100.05", "sq1": "65",
                    "sp2": "100.10", "sq2": "65", "bp1": "99.95", "bq1": "65",
                    "bp2": "99.90", "bq2": "65",
                }

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            broker = PaperBroker(
                MarketData(), root / "paper-orders-2026-11-27.json", 400_000,
                now=lambda: datetime(2026, 11, 27, 9, 15, 12, tzinfo=IST),
            )
            buy_no = broker.place_order(
                contract=contract, side="B", quantity=130, product_type="I",
                price_type="LMT", price=101, trigger_price=None,
                retention="IOC", remark="O915261127CEE",
            )
            buy = broker.order_snapshots([buy_no])[buy_no]
            self.assertEqual((buy.status, buy.filled_quantity), ("COMPLETE", 130))
            self.assertAlmostEqual(buy.average_price, 100.075)
            self.assertEqual(buy.raw["paper_fill_value"], "13009.75")
            sell_no = broker.place_order(
                contract=contract, side="S", quantity=130, product_type="I",
                price_type="LMT", price=99, trigger_price=None,
                retention="IOC", remark="O915261127CET1",
            )
            sell = broker.order_snapshots([sell_no])[sell_no]
            self.assertAlmostEqual(sell.average_price, 99.925)
            with (root / "trades-2026-11-27.csv").open(newline="", encoding="utf-8-sig") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([(row["lots"], row["fill_price"], row["gross_value"]) for row in rows], [
                ("2", "100.075", "13009.75"), ("2", "99.925", "12990.25")
            ])
            self.assertEqual(
                [(row["buy_price"], row["sell_price"]) for row in rows],
                [("100.075", ""), ("", "99.925")],
            )
            self.assertEqual(rows[-1]["average_buy_price_for_sell"], "100.075")
            self.assertEqual(rows[-1]["gross_realized_pnl_session"], "-19.50")

    def test_multi_lot_paper_order_partially_fills_or_cancels_without_depth(self):
        contract = OptionContract(
            "NFO", "101", "NIFTY27NOV26C25800", "CE", 25800, "27NOV26", 65, 0.05
        )

        class MarketData:
            quote_data = {"lp": "100", "sp1": "100.05", "sq1": "65", "bp1": "99.95"}

            def quote(self, requested):
                return self.quote_data

        with tempfile.TemporaryDirectory() as directory:
            market = MarketData()
            broker = PaperBroker(market, Path(directory) / "paper-orders-2026-11-27.json", 400_000)
            partial_no = broker.place_order(
                contract=contract, side="B", quantity=130, product_type="I",
                price_type="LMT", price=101, trigger_price=None,
                retention="IOC", remark="O915261127CEE",
            )
            partial = broker.order_snapshots([partial_no])[partial_no]
            self.assertEqual((partial.status, partial.filled_quantity), ("CANCELED", 65))
            market.quote_data = {"lp": "100", "sp1": "100.05", "bp1": "99.95"}
            broker._quote_cache.clear()
            missing_no = broker.place_order(
                contract=contract, side="B", quantity=130, product_type="I",
                price_type="LMT", price=101, trigger_price=None,
                retention="IOC", remark="O915261127CEA1",
            )
            missing = broker.order_snapshots([missing_no])[missing_no]
            self.assertEqual((missing.status, missing.filled_quantity), ("CANCELED", 0))
            self.assertIn("depth is unavailable", missing.raw["paper_fill_note"])

    def test_each_fill_prints_and_is_saved_to_today_csv_without_duplicates(self):
        contract = OptionContract(
            "NFO", "101", "NIFTY27NOV26C25800", "CE", 25800, "27NOV26", 65, 0.05
        )

        class MarketData:
            def quote(self, requested):
                return {"lp": "100", "sp1": "100.05", "bp1": "99.95"}

        current = lambda: datetime(2026, 11, 27, 9, 15, 12, tzinfo=IST)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = io.StringIO()
            with redirect_stdout(output):
                broker = PaperBroker(
                    MarketData(), root / "paper-orders-2026-11-27.json", 100_000, now=current
                )
                broker.place_order(
                    contract=contract, side="B", quantity=65, product_type="I",
                    price_type="LMT", price=101, trigger_price=None,
                    retention="IOC", remark="O915261127CEE",
                )
                csv_path = root / "trades-2026-11-27.csv"
                with csv_path.open(newline="", encoding="utf-8-sig") as handle:
                    self.assertEqual(len(list(csv.DictReader(handle))), 1)
                broker.place_order(
                    contract=contract, side="S", quantity=65, product_type="I",
                    price_type="LMT", price=99, trigger_price=None,
                    retention="IOC", remark="O915261127CET1",
                )
                PaperBroker(
                    MarketData(), root / "paper-orders-2026-11-27.json", 100_000, now=current
                )
            self.assertIn("[PAPER TRADE 09:15:12.000 IST] BUY CE", output.getvalue())
            self.assertIn("[PAPER TRADE 09:15:12.000 IST] SELL CE", output.getvalue())
            self.assertEqual(output.getvalue().count("[PAPER TRADE"), 2)
            with csv_path.open(newline="", encoding="utf-8-sig") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["order_no"] for row in rows], ["P000001", "P000002"])
            self.assertEqual(rows[-1]["gross_realized_pnl_session"], "-6.50")

    def test_test_now_refuses_unsettled_paper_session(self):
        contract = OptionContract(
            "NFO", "101", "NIFTY26NOV26C26000", "CE", 26000, "26NOV26", 75, 0.05
        )

        class MarketData:
            def quote(self, requested):
                return {"lp": "100", "sp1": "100.05", "bp1": "99.95"}

        with tempfile.TemporaryDirectory() as directory:
            broker = PaperBroker(MarketData(), Path(directory) / "orders.json", 100_000)
            broker.place_order(
                contract=contract, side="B", quantity=75, product_type="I",
                price_type="LMT", price=101, trigger_price=None,
                retention="IOC", remark="EARLIER-BUY",
            )
            with self.assertRaises(SafetyError):
                broker.require_flat_before_test()
            broker.place_order(
                contract=contract, side="S", quantity=75, product_type="I",
                price_type="LMT", price=99, trigger_price=None,
                retention="IOC", remark="EARLIER-SELL",
            )
            broker.require_flat_before_test()
            pending = broker.place_order(
                contract=contract, side="S", quantity=75, product_type="I",
                price_type="SL-LMT", price=90, trigger_price=91,
                retention="DAY", remark="OLD-STOP",
            )
            with self.assertRaises(SafetyError):
                broker.require_flat_before_test()
            broker.cancel_order(pending)
            broker.require_flat_before_test()

    def test_funds_check_includes_premium_already_spent(self):
        contract = OptionContract(
            "NFO", "101", "NIFTY26NOV26C26000", "CE", 26000, "26NOV26", 75, 0.05
        )

        class MarketData:
            def quote(self, requested):
                return {"lp": "100", "sp1": "100.05", "bp1": "99.95"}

        with tempfile.TemporaryDirectory() as directory:
            broker = PaperBroker(MarketData(), Path(directory) / "orders.json", 15_000)
            broker.ensure_funds(8_000)
            broker.place_order(
                contract=contract, side="B", quantity=75, product_type="I",
                price_type="LMT", price=101, trigger_price=None,
                retention="IOC", remark="ENTRY",
            )
            with self.assertRaises(SafetyError):
                broker.ensure_funds(8_000)

    def test_orders_are_simulated_and_stop_fills_from_quotes(self):
        contract = OptionContract(
            "NFO", "101", "NIFTY26NOV26C26000", "CE", 26000, "26NOV26", 75, 0.05
        )

        class MarketData:
            last_price = 100.0

            def quote(self, requested):
                self.last_contract = requested
                return {
                    "lp": str(self.last_price),
                    "sp1": str(self.last_price + 0.05),
                    "bp1": str(self.last_price - 0.05),
                }

        with tempfile.TemporaryDirectory() as directory:
            market = MarketData()
            broker = PaperBroker(market, Path(directory) / "orders.json", 1_000_000)
            entry = broker.place_order(
                contract=contract, side="B", quantity=75, product_type="I",
                price_type="LMT", price=101, trigger_price=None,
                retention="IOC", remark="ENTRY",
            )
            self.assertEqual(broker.order_snapshots({entry})[entry].status, "COMPLETE")
            stop = broker.place_order(
                contract=contract, side="S", quantity=75, product_type="I",
                price_type="SL-LMT", price=95, trigger_price=96,
                retention="DAY", remark="STOP",
            )
            self.assertEqual(broker.order_snapshots({stop})[stop].status, "TRIGGER_PENDING")
            market.last_price = 95.5
            stopped = broker.order_snapshots({stop})[stop]
            self.assertEqual(stopped.status, "COMPLETE")
            self.assertEqual(stopped.filled_quantity, 75)

    def test_impossible_option_book_cannot_create_paper_fill(self):
        contract = OptionContract(
            "NFO", "101", "NIFTY26NOV26C26000", "CE", 26000, "26NOV26", 75, 0.05
        )

        class MarketData:
            def quote(self, requested):
                return {"lp": "91.50", "bp1": "25645.15", "sp1": "91.70"}

        with tempfile.TemporaryDirectory() as directory:
            broker = PaperBroker(MarketData(), Path(directory) / "orders.json", 1_000_000)
            stop = broker.place_order(
                contract=contract, side="S", quantity=75, product_type="I",
                price_type="SL-LMT", price=90, trigger_price=92,
                retention="DAY", remark="BAD-BOOK-STOP",
            )
            snapshot = broker.order_snapshots({stop})[stop]
            self.assertEqual(snapshot.status, "OPEN")
            self.assertEqual(snapshot.filled_quantity, 0)
            self.assertEqual(snapshot.average_price, 0)

    def test_paper_legs_append_to_csv_for_their_ist_trading_date(self):
        result = {
            "date": "2026-11-24", "instrument": "NIFTY", "strike": 26000,
            "expiry": "26NOV26", "status": "complete",
            "legs": [{
                "name": "CE", "entry_filled": 75, "entry_price": 100,
                "entry_time": "2026-11-24T10:00:00+05:30",
                "exit_time": "2026-11-24T10:01:00+05:30",
                "average_exit_price": 104, "realized_pnl": 300,
                "exit_reasons": ["time_exit"],
                "contract": {"trading_symbol": "NIFTY26NOV26C26000"},
            }],
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path, count = _append_trade_csv(result, root, "paper", None)
            self.assertEqual((path.name, count), ("leg-summary-2026-11-24.csv", 1))
            # A historical CSV exported by Windows can have a UTF-8 BOM.
            path.write_text(path.read_text(encoding="utf-8"), encoding="utf-8-sig")
            self.assertEqual(_append_trade_csv(result, root, "paper", "test-100000"), (path, 1))

            next_day = {**result, "date": "2026-11-25"}
            next_path, count = _append_trade_csv(next_day, root, "paper", None)
            self.assertEqual((next_path.name, count), ("leg-summary-2026-11-25.csv", 1))

            with path.open(encoding="utf-8-sig") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["session_id"] for row in rows], ["2026-11-24", "test-100000"])
            self.assertEqual(rows[0]["gross_pnl"], "300.00")
            self.assertEqual(rows[0]["exit_reason"], "time_exit")
            self.assertEqual((rows[0]["buy_price"], rows[0]["sell_price"]), ("100.00", "104.00"))
            with next_path.open(encoding="utf-8") as handle:
                self.assertEqual([row["trade_date"] for row in csv.DictReader(handle)], ["2026-11-25"])

            empty_path, count = _append_trade_csv({"date": "2026-11-26"}, root, "paper", None)
            self.assertEqual(count, 0)
            self.assertFalse(empty_path.exists())


class PaperTradeLogTests(unittest.TestCase):
    def test_missing_fill_time_still_keeps_every_trade(self):
        contract = OptionContract("NFO", "101", "NIFTY01DEC26C25800", "CE", 25800, "01DEC26", 65, 0.05)
        orders = [
            OrderSnapshot(
                "P000003", "COMPLETE", 65, 65, 110, contract.trading_symbol,
                "S", "O915261127CET1",
                {"fill_time": "2026-11-27T09:16:10+05:30", "contract": asdict(contract)},
            ),
            OrderSnapshot(
                "P000002", "COMPLETE", 65, 65, 100, contract.trading_symbol,
                "B", "O915261127CEE", {"contract": asdict(contract)},
            ),
        ]
        rows = paper_trade_rows(orders, datetime(2026, 11, 27).date())
        self.assertEqual([row["order_no"] for row in rows], ["P000002", "P000003"])
        self.assertEqual(rows[0]["fill_time_ist"], "")
        self.assertEqual(rows[1]["gross_realized_pnl_session"], "650.00")

    def test_next_day_start_repairs_missing_csv_and_preserves_old_summary(self):
        contract = OptionContract("NFO", "101", "NIFTY01DEC26C25800", "CE", 25800, "01DEC26", 65, 0.05)
        order = OrderSnapshot(
            "P000001", "COMPLETE", 65, 65, 100, contract.trading_symbol,
            "B", "O915261126CEE",
            {"fill_time": "2026-11-26T09:15:12+05:30", "contract": asdict(contract)},
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "paper-orders-2026-11-26.json").write_text(
                json.dumps({"orders": [asdict(order)]}), encoding="utf-8"
            )
            legacy = root / "trades-2026-11-25.csv"
            legacy.write_text("session_id,mode,trade_date\nold,paper,2026-11-25\n", encoding="utf-8")
            (root / "paper-orders-2026-11-25.json").write_text(
                json.dumps({"orders": [asdict(order)]}), encoding="utf-8"
            )
            repaired, errors = reconcile_saved_paper_csvs(root, datetime(2026, 11, 27).date())
            self.assertEqual(errors, [])
            self.assertEqual([(path.name, count) for path, count in repaired], [
                ("trades-2026-11-26.csv", 1)
            ])
            self.assertIn("old,paper", legacy.read_text(encoding="utf-8"))
            with (root / "trades-2026-11-26.csv").open(newline="", encoding="utf-8-sig") as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 1)

    def test_next_day_start_repairs_csv_missing_a_later_fill(self):
        day = datetime(2026, 11, 26).date()
        contract = OptionContract("NFO", "101", "NIFTY26NOV26C25800", "CE", 25800, "26NOV26", 65, 0.05)
        buy = OrderSnapshot(
            "P000001", "COMPLETE", 65, 65, 100, contract.trading_symbol,
            "B", "O915261126CEE",
            {"fill_time": "2026-11-26T09:15:11+05:30", "contract": asdict(contract)},
        )
        sell = OrderSnapshot(
            "P000002", "COMPLETE", 65, 65, 110, contract.trading_symbol,
            "S", "O915261126CET1",
            {"fill_time": "2026-11-26T09:16:11+05:30", "contract": asdict(contract)},
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_paper_trade_csv([buy], root, day)
            (root / "paper-orders-2026-11-26.json").write_text(
                json.dumps({"orders": [asdict(buy), asdict(sell)]}), encoding="utf-8"
            )
            repaired, errors = reconcile_saved_paper_csvs(root, datetime(2026, 11, 27).date())
            self.assertEqual(errors, [])
            self.assertEqual([(path.name, count) for path, count in repaired], [
                ("trades-2026-11-26.csv", 2)
            ])
            with (root / "trades-2026-11-26.csv").open(newline="", encoding="utf-8-sig") as handle:
                self.assertEqual([row["order_no"] for row in csv.DictReader(handle)], [
                    "P000001", "P000002"
                ])

    def test_all_fills_are_chronological_and_session_pnl_stays_separate(self):
        ce = OptionContract("NFO", "101", "NIFTY01DEC26C25800", "CE", 25800, "01DEC26", 65, 0.05)
        pe = OptionContract("NFO", "102", "NIFTY01DEC26P25800", "PE", 25800, "01DEC26", 65, 0.05)

        def filled(number, clock, contract, side, quantity, price, remark):
            return OrderSnapshot(
                f"P{number:06d}", "COMPLETE", quantity, quantity, price,
                contract.trading_symbol, side, remark,
                {"fill_time": f"2026-11-27T{clock}+05:30", "contract": asdict(contract)},
            )

        orders = [
            filled(7, "09:17:21.000", ce, "S", 65, 160, "PT261127091618CET1"),
            filled(3, "09:15:20.720", ce, "B", 65, 110, "O915261127CEA1"),
            filled(5, "09:15:38.511", pe, "S", 65, 80, "O915261127RC2"),
            filled(2, "09:15:12.876", pe, "B", 65, 90, "O915261127PEE"),
            filled(6, "09:16:23.000", ce, "B", 65, 150, "PT261127091618CEE"),
            filled(1, "09:15:12.875", ce, "B", 65, 100, "O915261127CEE"),
            filled(4, "09:15:36.709", ce, "S", 130, 120, "O915261127RC1"),
        ]
        day = datetime(2026, 11, 27).date()
        rows = paper_trade_rows(orders, day)
        self.assertEqual([row["order_no"] for row in rows], [
            "P000001", "P000002", "P000003", "P000004",
            "P000005", "P000006", "P000007",
        ])
        self.assertEqual(rows[3]["gross_realized_pnl_this_fill"], "1950.00")
        self.assertEqual((rows[0]["buy_price"], rows[0]["sell_price"]), ("100.00", ""))
        self.assertEqual((rows[3]["buy_price"], rows[3]["sell_price"]), ("", "120.00"))
        self.assertEqual(rows[3]["average_buy_price_for_sell"], "105.00")
        self.assertEqual(rows[4]["gross_realized_pnl_session"], "1300.00")
        self.assertEqual(rows[6]["gross_realized_pnl_session"], "650.00")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old_csv = root / "trades-2026-11-27.csv"
            old_csv.write_text("session_id,mode,trade_date\nold,paper,2026-11-27\n", encoding="utf-8")
            path, count = write_paper_trade_csv(orders, root, day)
            self.assertEqual((path, count), (old_csv, 7))
            self.assertTrue((root / "leg-summary-2026-11-27.csv").exists())
            write_paper_trade_csv(orders, root, day)
            with path.open(newline="", encoding="utf-8-sig") as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 7)


class LiveTradeLogTests(unittest.TestCase):
    def test_future_live_session_exports_algo_and_manual_fills_separately(self):
        class FixedClock:
            def __init__(self, broker_project):
                pass

            def sync(self):
                return "mock clock"

            def now(self):
                return datetime(2026, 11, 27, 9, 15, 9, tzinfo=IST)

        class Broker:
            def order_book(self):
                return [
                    OrderSnapshot("100", "COMPLETE", 65, 65, 100, "NIFTY01DEC26C25900", "B", "O915261127CEE", {"ls": "65"}),
                    OrderSnapshot("101", "COMPLETE", 65, 65, 110, "NIFTY01DEC26C25900", "S", "O915261127CET1", {"ls": "65"}),
                    OrderSnapshot("900", "COMPLETE", 65, 65, 200, "NIFTY01DEC26P25900", "B", "MANUAL", {"ls": "65"}),
                ]

            def trade_book(self):
                return [
                    {"norenordno": "100", "flid": "1", "fltm": "09:15:11 27-11-2026", "flqty": "65", "flprc": "100", "tsym": "NIFTY01DEC26C25900", "trantype": "B"},
                    {"norenordno": "900", "flid": "3", "fltm": "09:15:20 27-11-2026", "flqty": "65", "flprc": "200", "tsym": "NIFTY01DEC26P25900", "trantype": "B"},
                    {"norenordno": "101", "flid": "2", "fltm": "09:16:11 27-11-2026", "flqty": "65", "flprc": "110", "tsym": "NIFTY01DEC26C25900", "trantype": "S"},
                ]

        class FinishedStrategy:
            def run(self):
                return {
                    "date": "2026-11-27", "status": "complete", "instrument": "NIFTY",
                    "lots": 1, "legs": [{
                        "name": "CE", "quantity": 65, "entry_filled": 65,
                        "entry_price": 100, "entry_value": 6500,
                        "exited_quantity": 65, "average_exit_price": 110,
                        "realized_pnl": 650,
                        "contract": {"lot_size": 65, "trading_symbol": "NIFTY01DEC26C25900"},
                    }],
                }

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _config(root)
            args = ["run_strategy.py", "--config", str(root / "config.json"), "--live"]
            with patch("sys.argv", args), patch("run_strategy.ROOT", root), \
                 patch("run_strategy.TrustedClock", FixedClock), \
                 patch("run_strategy.ShoonyaBroker.connect", return_value=Broker()), \
                 patch("run_strategy.OpeningStraddleStrategy", return_value=FinishedStrategy()), \
                 patch("run_strategy._wait_for_prepare_window"), \
                 patch("run_strategy._validate_setup", return_value=[]), \
                 patch.dict("run_strategy.os.environ", {"SHOONYA_ALGO_ID": "TEST-ID"}):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(run_strategy_main(), 0)
            live_dir = root / "runtime" / "live"
            with (live_dir / "trades-2026-11-27.csv").open(newline="", encoding="utf-8-sig") as handle:
                algo_rows = list(csv.DictReader(handle))
            with (live_dir / "account-trades-2026-11-27.csv").open(newline="", encoding="utf-8-sig") as handle:
                account_rows = list(csv.DictReader(handle))
            self.assertEqual([row["fill_id"] for row in algo_rows], ["1", "2"])
            self.assertEqual([row["fill_id"] for row in account_rows], ["1", "3", "2"])

    def test_read_only_live_export_command_works_while_live_trading_is_disabled(self):
        class FixedClock:
            def __init__(self, broker_project):
                pass

            def sync(self):
                return "mock clock"

            def now(self):
                return datetime(2026, 11, 27, 9, 20, tzinfo=IST)

        class Broker:
            def order_book(self):
                return [OrderSnapshot(
                    "100", "COMPLETE", 65, 65, 100,
                    "NIFTY01DEC26C25900", "B", "O915261127CEE", {"ls": "65"},
                )]

            def trade_book(self):
                return [{
                    "norenordno": "100", "flid": "1", "fltm": "09:15:12 27-11-2026",
                    "flqty": "65", "flprc": "100", "tsym": "NIFTY01DEC26C25900",
                    "trantype": "B", "remarks": "O915261127CEE", "ls": "65",
                }]

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _config(root)
            for export_mode in ("--export-live-csv", "--export-account-csv"):
                args = ["run_strategy.py", "--config", str(root / "config.json"), export_mode]
                with patch("sys.argv", args), patch("run_strategy.ROOT", root), \
                     patch("run_strategy.TrustedClock", FixedClock), \
                     patch("run_strategy.ShoonyaBroker.connect", return_value=Broker()) as connect, \
                     patch("run_strategy._validate_setup", return_value=[]):
                    self.assertEqual(run_strategy_main(), 0)
                self.assertEqual(connect.call_args.kwargs["algo_id"], "")
            with (root / "runtime" / "live" / "trades-2026-11-27.csv").open(
                newline="", encoding="utf-8-sig"
            ) as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([(row["order_no"], row["fill_id"]) for row in rows], [("100", "1")])
            self.assertTrue((root / "runtime" / "live" / "account-trades-2026-11-27.csv").exists())

    def test_live_csv_records_each_broker_fill_in_time_order_without_manual_trades(self):
        day = datetime(2026, 11, 27).date()
        prefix = "O915261127"
        symbol = "NIFTY01DEC26C25900"
        orders = [
            OrderSnapshot("100", "COMPLETE", 130, 130, 100.025, symbol, "B", prefix + "CEE", {"ls": "65"}),
            OrderSnapshot("101", "COMPLETE", 130, 130, 110, symbol, "S", prefix + "CET1", {"ls": "65"}),
            OrderSnapshot("900", "COMPLETE", 65, 65, 200, symbol, "B", "MANUAL", {"ls": "65"}),
        ]
        fills = [
            {"norenordno": "101", "flid": "31", "fltm": "09:16:10 27-11-2026", "flqty": "130", "flprc": "110", "tsym": symbol, "trantype": "S", "remarks": ""},
            {"norenordno": "100", "flid": "22", "fltm": "09:15:12 27-11-2026", "flqty": "65", "flprc": "100.05", "tsym": symbol, "trantype": "B", "remarks": prefix + "CEE", "ls": "65"},
            {"norenordno": "900", "flid": "99", "fltm": "09:15:11 27-11-2026", "flqty": "65", "flprc": "200", "tsym": symbol, "trantype": "B", "remarks": "MANUAL", "ordersource": "WEB", "exch": "NFO"},
            {"norenordno": "100", "flid": "21", "fltm": "09:15:11 27-11-2026", "flqty": "65", "flprc": "100", "tsym": symbol, "trantype": "B", "remarks": prefix + "CEE", "ls": "65"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path, count, unknown = write_live_trade_csv(fills, orders, root, day, prefix)
            self.assertEqual((count, unknown), (3, 0))
            with path.open(newline="", encoding="utf-8-sig") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["fill_id"] for row in rows], ["21", "22", "31"])
            self.assertEqual([row["action"] for row in rows], ["BUY", "BUY", "SELL"])
            self.assertEqual(
                [(row["buy_price"], row["sell_price"]) for row in rows],
                [("100.00", ""), ("100.05", ""), ("", "110.00")],
            )
            self.assertEqual([row["lots"] for row in rows], ["1", "1", "2"])
            self.assertEqual([row["purpose"] for row in rows], ["initial_buy", "initial_buy", "time_exit"])
            self.assertEqual(write_live_trade_csv(list(reversed(fills)), orders, root, day, prefix)[1], 3)
            with path.open(newline="", encoding="utf-8-sig") as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 3)
            account_path, account_count, _ = write_live_trade_csv(fills, orders, root, day, None)
            self.assertEqual((account_path.name, account_count), ("account-trades-2026-11-27.csv", 4))
            with account_path.open(newline="", encoding="utf-8-sig") as handle:
                account_rows = list(csv.DictReader(handle))
            self.assertIn("99", [row["fill_id"] for row in account_rows])
            self.assertEqual(next(row["order_source"] for row in account_rows if row["fill_id"] == "99"), "WEB")
            original = path.read_bytes()
            with self.assertRaisesRegex(ValueError, "missing fills"):
                write_live_trade_csv(fills[:3], orders, root, day, prefix)
            self.assertEqual(path.read_bytes(), original)

    def test_live_csv_marks_invalid_broker_time_without_inventing_one(self):
        day = datetime(2026, 11, 27).date()
        prefix = "O915261127"
        symbol = "NIFTY01DEC26P25900"
        order = OrderSnapshot("102", "COMPLETE", 65, 65, 90, symbol, "B", prefix + "PEE", {"ls": "65"})
        trade = {"norenordno": "102", "flid": "44", "fltm": "01-01-1980 00:00:00", "flqty": "65", "flprc": "90", "tsym": symbol, "trantype": "B"}
        with tempfile.TemporaryDirectory() as directory:
            path, count, unknown = write_live_trade_csv([trade], [order], Path(directory), day, prefix)
            self.assertEqual((count, unknown), (1, 1))
            with path.open(newline="", encoding="utf-8-sig") as handle:
                row = next(csv.DictReader(handle))
            self.assertEqual((row["fill_time_ist"], row["time_status"]), ("", "unverified"))
            self.assertEqual(row["broker_fill_time_raw"], "01-01-1980 00:00:00")


class FakeClock:
    def __init__(self):
        self.current = datetime(2026, 11, 24, 9, 15, 9, tzinfo=IST)
        self.elapsed = 0.0

    def now(self):
        return self.current

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        self.elapsed += seconds
        self.current = self.current.fromtimestamp(self.current.timestamp() + seconds, IST)


class FakeBroker:
    def __init__(self, clock, prices=None, *, delay_first_check=False, reject_add_funds=False):
        self.clock = clock
        self.prices = prices or {}
        self.delay_first_check = delay_first_check
        self.reject_add_funds = reject_add_funds
        self.funds_checks = 0
        self.delayed = False
        self.orders = {}
        self.next_order = 1
        self.placement_sequence = []
        self.contracts = {
            "CE": OptionContract("NFO", "101", "NIFTY26NOV26C26000", "CE", 26000, "26NOV26", 75, 0.05),
            "PE": OptionContract("NFO", "102", "NIFTY26NOV26P26000", "PE", 26000, "26NOV26", 75, 0.05),
        }

    def nearest_expiry(self, instrument, now):
        return "26NOV26"

    def spot_quote(self, instrument):
        updated = datetime(2026, 11, 24, 9, 15, 10, tzinfo=IST)
        return {"stat": "Ok", "lp": "26001", "lut": str(int(updated.timestamp()))}

    def resolve_option(self, instrument, expiry, strike, option_type):
        assert strike == 26000
        return self.contracts[option_type]

    def resolve_trading_symbol(self, symbol):
        return next(contract for contract in self.contracts.values() if contract.trading_symbol == symbol)

    def quote(self, contract):
        if self.delay_first_check and not self.delayed and self.clock.now().strftime("%H:%M:%S") == "09:15:20":
            self.delayed = True
            self.clock.sleep(6)
        at = self.clock.now().strftime("%H:%M:%S")
        lp = self.prices.get(at, {}).get(contract.option_type, 100)
        return {"stat": "Ok", "lp": str(lp), "sp1": str(lp + 0.05), "bp1": str(lp - 0.05), "uc": "200", "lc": "1"}

    def ensure_funds(self, required):
        assert required > 0
        self.funds_checks += 1
        if self.reject_add_funds and self.funds_checks > 1:
            raise SafetyError("No cash available for the additional lots")

    def place_order(
        self, *, contract, side, quantity, product_type, price_type, price,
        trigger_price, retention, remark
    ):
        order_no = str(self.next_order)
        self.next_order += 1
        quote = self.quote(contract)
        avg = float(quote["sp1"] if side == "B" else quote["bp1"])
        self.orders[order_no] = OrderSnapshot(
            order_no, "COMPLETE", quantity, quantity, avg, contract.trading_symbol, side, remark,
            {"fill_time": self.clock.now().isoformat(timespec="milliseconds")},
        )
        self.placement_sequence.append((contract.option_type, side, price_type, retention, remark, self.clock.now().strftime("%H:%M:%S")))
        return order_no

    def cancel_order(self, order_no):
        order = self.orders[order_no]
        if order.status in {"OPEN", "TRIGGER_PENDING", "PENDING"}:
            order.status = "CANCELED"

    def order_snapshots(self, order_nos):
        return {order_no: self.orders[order_no] for order_no in order_nos if order_no in self.orders}

    def orders_by_remark_prefix(self, prefix):
        return [order for order in self.orders.values() if order.remarks.startswith(prefix)]


def _config(tmp_path: Path) -> StrategyConfig:
    raw = {
        "broker_project": str(tmp_path),
        "instrument": "NIFTY",
        "lots": 1,
        "entry_time": "09:15:10",
        "exit_time": "09:16:10",
        "add_interval_seconds": 10,
        "max_add_lateness_seconds": 5,
        "product_type": "I",
        "entry_price_buffer_pct": 1,
        "exit_price_buffer_pct": 1,
        "max_entry_lateness_seconds": 5,
        "entry_fill_timeout_seconds": 2,
        "exit_fill_timeout_seconds": 2,
        "max_exit_attempts": 2,
        "poll_interval_seconds": 1,
        "prepare_seconds_before_entry": 30,
        "funds_safety_buffer_pct": 5,
        "paper_capital": 1000000,
        "require_fresh_market_date": True,
        "algo_id_env": "SHOONYA_ALGO_ID",
        "live_trading_enabled": False,
    }
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(raw), encoding="utf-8")
    return StrategyConfig.load(config_file)


class StrategyFlowTests(unittest.TestCase):
    def test_profit_scaled_lots_increase_with_profit_and_remain_capped(self):
        self.assertEqual(profit_scaled_add_lots(100, 100, 2, 3), 0)
        self.assertEqual(profit_scaled_add_lots(100, 101, 2, 3), 1)
        self.assertEqual(profit_scaled_add_lots(100, 102, 2, 3), 2)
        self.assertEqual(profit_scaled_add_lots(100, 110, 2, 3), 3)
        self.assertEqual(profit_scaled_add_lots(100, 108, 2, 5), 5)

    def test_paper_entry_lots_setting_does_not_change_live_lots(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp_path = Path(directory)
            _config(tmp_path)
            config_path = tmp_path / "config.json"
            raw = json.loads(config_path.read_text(encoding="utf-8"))
            raw["paper_initial_lots"] = 2
            config_path.write_text(json.dumps(raw), encoding="utf-8")
            config = StrategyConfig.load(config_path)
            self.assertEqual((config.lots, config.paper_initial_lots), (1, 2))
            raw["lots"] = 2
            config_path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "live mode"):
                StrategyConfig.load(config_path)

    def _run(self, tmp_path, clock, broker):
        return OpeningStraddleStrategy(
            broker,
            _config(tmp_path),
            StateStore(tmp_path / "runtime", clock.now().date()),
            now=clock.now,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        ).run()

    def test_adds_each_profitable_leg_and_exits_all_lots_at_091610(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp_path = Path(directory)
            clock = FakeClock()
            broker = FakeBroker(clock, {
                "09:15:10": {"CE": 100, "PE": 100},
                "09:15:20": {"CE": 110, "PE": 90},
                "09:15:30": {"CE": 110, "PE": 90},
                "09:15:40": {"CE": 110, "PE": 110},
                "09:15:50": {"CE": 90, "PE": 90},
                "09:16:00": {"CE": 100, "PE": 110},
                "09:16:10": {"CE": 100, "PE": 110},
            })
            output = io.StringIO()
            with redirect_stdout(output):
                result = self._run(tmp_path, clock, broker)
            self.assertEqual(result["status"], "complete")
            self.assertIn("[P&L AFTER ENTRY]", output.getvalue())
            self.assertIn("[P&L 09:15:20 IST]", output.getvalue())
            self.assertIn("[P&L FINAL]", output.getvalue())
            legs = {leg["name"]: leg for leg in result["legs"]}
            self.assertEqual((legs["CE"]["entry_filled"], legs["PE"]["entry_filled"]), (300, 225))
            self.assertEqual((legs["CE"]["exited_quantity"], legs["PE"]["exited_quantity"]), (300, 225))
            self.assertAlmostEqual(legs["CE"]["entry_price"], 107.55)
            self.assertAlmostEqual(legs["PE"]["entry_price"], 106.7166666667)
            self.assertEqual([check["status"] for check in result["checks"]], [
                "processed", "processed", "processed", "no_profitable_leg", "processed"
            ])
            self.assertEqual([datetime.fromisoformat(check["scheduled_at"]).strftime("%H:%M:%S") for check in result["checks"]], [
                "09:15:20", "09:15:30", "09:15:40", "09:15:50", "09:16:00"
            ])
            additions = [item for item in broker.placement_sequence if "A" in item[4]]
            self.assertEqual([(item[0], item[5]) for item in additions], [
                ("CE", "09:15:20"), ("CE", "09:15:30"),
                ("CE", "09:15:40"), ("PE", "09:15:40"), ("PE", "09:16:00"),
            ])
            timed_sells = [item for item in broker.placement_sequence if item[1:3] == ("S", "LMT")]
            self.assertEqual({item[0] for item in timed_sells}, {"CE", "PE"})
            self.assertTrue(all(item[3] == "IOC" for item in timed_sells))
            self.assertTrue(all(item[5] == "09:16:10" for item in timed_sells))
            self.assertEqual(result["scheduled_entry"], "2026-11-24T09:15:10+05:30")
            self.assertTrue(result["entry_signal_observed_at"].startswith("2026-11-24T09:15:10"))
            self.assertEqual(result["scheduled_exit"], "2026-11-24T09:16:10+05:30")
            self.assertTrue(result["exit_signal_observed_at"].startswith("2026-11-24T09:16:10"))
            csv_path, count = _append_trade_csv(result, tmp_path, "paper", None)
            self.assertEqual(count, 2)
            with csv_path.open(newline="", encoding="utf-8") as handle:
                rows = {row["leg"]: row for row in csv.DictReader(handle)}
            self.assertEqual((rows["CE"]["lots"], rows["PE"]["lots"]), ("4", "3"))
            self.assertEqual((rows["CE"]["add_filled_lots"], rows["PE"]["add_filled_lots"]), ("3", "2"))

    def test_paper_two_lot_entry_keeps_one_lot_additions(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp_path = Path(directory)
            clock = FakeClock()
            broker = FakeBroker(clock, {"09:15:20": {"CE": 110, "PE": 90}})
            config = replace(_config(tmp_path), lots=2)
            result = OpeningStraddleStrategy(
                broker, config, StateStore(tmp_path / "runtime", clock.now().date()),
                now=clock.now, sleep=clock.sleep, monotonic=clock.monotonic,
            ).run()
            self.assertEqual(result["status"], "complete")
            entries = [order for order in broker.orders.values() if order.remarks.endswith("E")]
            additions = [order for order in broker.orders.values() if "A" in order.remarks]
            self.assertEqual(sorted(order.quantity for order in entries), [150, 150])
            self.assertEqual([order.quantity for order in additions], [75])
            legs = {leg["name"]: leg for leg in result["legs"]}
            self.assertEqual((legs["CE"]["entry_filled"], legs["PE"]["entry_filled"]), (225, 150))

    def test_dynamic_paper_add_scales_to_three_lots_within_risk_caps(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp_path = Path(directory)
            clock = FakeClock()
            broker = FakeBroker(clock, {"09:15:20": {"CE": 110, "PE": 90}})
            config = replace(
                _config(tmp_path),
                lots=2,
                paper_capital=400_000,
                paper_dynamic_adds=True,
            )
            result = OpeningStraddleStrategy(
                broker, config, StateStore(tmp_path / "runtime", clock.now().date()),
                now=clock.now, sleep=clock.sleep, monotonic=clock.monotonic,
            ).run()
            additions = [order for order in broker.orders.values() if "A" in order.remarks]
            self.assertEqual([(order.side, order.quantity) for order in additions], [("B", 225)])
            decision = result["checks"][0]["legs"]["CE"]
            self.assertEqual(
                (decision["desired_add_lots"], decision["risk_approved_add_lots"]),
                (3, 3),
            )
            self.assertLessEqual(
                result["checks"][0]["risk_budget"]["planned_add_premium"],
                40_000,
            )

    def test_dynamic_paper_add_pauses_when_combined_loss_limit_is_reached(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp_path = Path(directory)
            clock = FakeClock()
            broker = FakeBroker(clock, {"09:15:20": {"CE": 110, "PE": 1}})
            config = replace(
                _config(tmp_path),
                lots=2,
                paper_capital=400_000,
                paper_dynamic_adds=True,
            )
            result = OpeningStraddleStrategy(
                broker, config, StateStore(tmp_path / "runtime", clock.now().date()),
                now=clock.now, sleep=clock.sleep, monotonic=clock.monotonic,
            ).run()
            self.assertEqual(result["checks"][0]["status"], "risk_loss_pause")
            self.assertEqual(
                result["checks"][0]["legs"]["CE"]["skip_reason"],
                "combined_loss_limit_reached",
            )
            self.assertFalse(any("A" in order.remarks for order in broker.orders.values()))

    def test_two_lot_paper_session_writes_all_fills_to_daily_csv(self):
        class DepthMarket(FakeBroker):
            def quote(self, contract):
                quote = super().quote(contract)
                quote.update({"sq1": "750", "bq1": "750"})
                return quote

        with tempfile.TemporaryDirectory() as directory:
            tmp_path = Path(directory)
            clock = FakeClock()
            market = DepthMarket(clock, {"09:15:20": {"CE": 110, "PE": 90}})
            broker = PaperBroker(
                market, tmp_path / "paper-orders-2026-11-24.json", 400_000,
                now=clock.now,
            )
            config = replace(_config(tmp_path), lots=2, paper_capital=400_000)
            result = OpeningStraddleStrategy(
                broker, config, StateStore(tmp_path / "runtime", clock.now().date()),
                now=clock.now, sleep=clock.sleep, monotonic=clock.monotonic,
            ).run()
            self.assertEqual(result["status"], "complete")
            with (tmp_path / "trades-2026-11-24.csv").open(newline="", encoding="utf-8-sig") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([(row["action"], row["leg"], row["lots"]) for row in rows], [
                ("BUY", "CE", "2"), ("BUY", "PE", "2"), ("BUY", "CE", "1"),
                ("SELL", "CE", "3"), ("SELL", "PE", "2"),
            ])
            self.assertEqual(len({row["order_no"] for row in rows}), len(rows))
            summary_path, summary_count = _append_trade_csv(result, tmp_path, "paper", None)
            self.assertEqual(summary_count, 2)
            with summary_path.open(newline="", encoding="utf-8") as handle:
                summary = {row["leg"]: row for row in csv.DictReader(handle)}
            self.assertEqual((summary["CE"]["initial_lots"], summary["CE"]["add_filled_lots"]), ("2", "1"))
            self.assertEqual((summary["PE"]["initial_lots"], summary["PE"]["add_filled_lots"]), ("2", "0"))

    def test_no_leg_in_profit_means_no_additions(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp_path = Path(directory)
            clock = FakeClock()
            broker = FakeBroker(clock)
            result = self._run(tmp_path, clock, broker)
            self.assertEqual(result["status"], "complete")
            self.assertEqual([leg["entry_filled"] for leg in result["legs"]], [75, 75])
            self.assertTrue(all(check["status"] == "no_profitable_leg" for check in result["checks"]))
            self.assertFalse(any("A" in item[4] for item in broker.placement_sequence))

    def test_late_quote_skips_only_its_check(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp_path = Path(directory)
            clock = FakeClock()
            broker = FakeBroker(clock, {
                "09:15:30": {"CE": 110, "PE": 100},
            }, delay_first_check=True)
            result = self._run(tmp_path, clock, broker)
            self.assertEqual(result["checks"][0]["status"], "quotes_too_late")
            self.assertEqual(result["checks"][1]["status"], "processed")
            additions = [item for item in broker.placement_sequence if "A" in item[4]]
            self.assertEqual([(item[0], item[5]) for item in additions], [("CE", "09:15:30")])

    def test_insufficient_funds_skips_all_qualifying_additions(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp_path = Path(directory)
            clock = FakeClock()
            broker = FakeBroker(clock, {
                "09:15:20": {"CE": 110, "PE": 110},
            }, reject_add_funds=True)
            result = self._run(tmp_path, clock, broker)
            self.assertEqual(result["checks"][0]["status"], "insufficient_funds")
            self.assertEqual([leg["entry_filled"] for leg in result["legs"]], [75, 75])
            self.assertFalse(any("A" in item[4] for item in broker.placement_sequence))


if __name__ == "__main__":
    unittest.main()

