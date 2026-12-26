"""Offline tests for the paper-trading strategy and its two entrypoints."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from http.client import IncompleteRead
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from python import bind
from python import main as live


D = Decimal
ROOT = Path(__file__).resolve().parents[1]


def setUpModule():
    guard = patch("socket.socket.connect", side_effect=AssertionError("Offline suite attempted network access"))
    guard.start()
    unittest.addModuleCleanup(guard.stop)


def et(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=live.NY)


def bars_for(day=23, *, falling=False):
    step = -0.15 if falling else 0.15
    stamps = [et(day - 1, 13) + i * live.BAR_INTERVAL for i in range(30)]
    stamps.extend(et(day, 9, 30) + i * live.BAR_INTERVAL for i in range(6))
    bars = []
    for i, stamp in enumerate(stamps):
        close = 100 + step * i + (i % 2) * 0.02
        bars.append(live.Bar(stamp, close - step / 2, close + 0.1, close - 0.1, close, 100))
    return bars


def position(symbol="AAPL", qty="3.125", avg="100", mark="100", asset_class="stock"):
    return {"symbol": symbol, "qty": qty, "avg_cost": avg, "mark_price": mark, "asset_class": asset_class}


def clock(*, opens=True, session="regular"):
    return {"classes": [
        {"asset_class": "crypto", "open": True, "session": "always", "takes_market_orders": True},
        {"asset_class": "stock", "open": opens, "session": session, "takes_market_orders": True},
    ]}


class SandboxTests(unittest.TestCase):
    def run_sandbox(self, source, out):
        return subprocess.run([sys.executable, str(ROOT / "main.py")], capture_output=True,
                              env={**os.environ, "MAKEFUN_BOT_DIR": str(source), "MAKEFUN_OUTPUT_DIR": str(out)},
                              text=True, check=False)

    def test_copies_receipt_bytes_into_new_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            source, out = Path(temp), Path(temp) / "nested" / "output"
            content = b'{"receipt": {"example": "\xc3\xa9"}}\r\n'
            (source / "PREDICTED.json").write_bytes(content)
            result = self.run_sandbox(source, out)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((out / "PREDICTED.json").read_bytes(), content)

    def test_missing_receipt_exits_cleanly(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "output"
            result = self.run_sandbox(Path(temp), out)
            self.assertEqual(result.returncode, 1)
            self.assertIn("Could not copy PREDICTED.json", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse((out / "PREDICTED.json").exists())


class BindTests(unittest.TestCase):
    def test_nonce_known_vector_and_format(self):
        args = ("predicted-stocks-week-01", "account-example", "agent-example")
        nonce = bind.compute_bind_nonce(*args)
        self.assertEqual(nonce, "mf1:xvquclxtvlahwyadwfqsrpqza7tr64hkhr3lzdzy")
        self.assertEqual(nonce, bind.compute_bind_nonce(*args))
        self.assertEqual(len(nonce), 44)
        self.assertRegex(nonce, r"\Amf1:[a-z2-7]{40}\Z")
        self.assertNotEqual(nonce, bind.compute_bind_nonce(*args[:2], "another-agent"))

    def test_bind_defaults_headers_and_receipt_output(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "receipt.json"
            env = {"CT_API_KEY": "example", "MAKEFUN_ACCOUNT_ID": "account-example",
                   "PREDICTED_AGENT_ID": "agent-example", "PREDICTED_AGENT_HANDLE": "redwood",
                   "PREDICTED_OUT": str(out)}
            nonce = bind.compute_bind_nonce(bind.SLUG, env["MAKEFUN_ACCOUNT_ID"], env["PREDICTED_AGENT_ID"])
            order = {"id": "order-example", "client_order_id": nonce, "agent_id": env["PREDICTED_AGENT_ID"]}
            receipt = {"client_order_id": nonce, "order_id": order["id"], "signature": "fixture-signature"}
            response = {"OrderAccepted": {"order": order, "receipt": receipt}}
            with patch.dict(os.environ, env, clear=True), patch.object(bind, "build_opener") as opener, \
                    patch("sys.stdout", new_callable=io.StringIO):
                opener.return_value.open.return_value = io.BytesIO(json.dumps(response).encode())
                self.assertEqual(bind.main(), 0)
                request = opener.return_value.open.call_args.args[0]
                self.assertEqual(request.full_url, "https://api.predicted.gg/v1/orders")
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(request.get_header("User-agent"), bind.USER_AGENT)
                self.assertEqual(request.get_header("Authorization"), "Bearer example")
                self.assertEqual(json.loads(request.data), {
                    "symbol": "BTC-USD", "asset_class": "crypto", "side": "buy", "type": "limit",
                    "qty": "0.0001", "limit_price": "1", "time_in_force": "gtc", "client_order_id": nonce,
                })
            self.assertEqual(json.loads(out.read_text(encoding="utf-8")),
                             {"handle": "redwood", "order": order, "receipt": receipt})


    def test_bind_rejects_unsigned_receipts_and_truncated_http(self):
        env = {"CT_API_KEY": "example", "MAKEFUN_ACCOUNT_ID": "account-example",
               "PREDICTED_AGENT_ID": "agent-example", "PREDICTED_AGENT_HANDLE": "redwood"}
        nonce = bind.compute_bind_nonce(bind.SLUG, env["MAKEFUN_ACCOUNT_ID"], env["PREDICTED_AGENT_ID"])
        order = {"client_order_id": nonce, "agent_id": env["PREDICTED_AGENT_ID"]}
        with patch.dict(os.environ, env, clear=True), patch.object(bind, "api_json") as api, \
                patch.object(bind, "write_json_atomic") as write, patch("sys.stderr", new_callable=io.StringIO) as err:
            for signature in ({}, {"signature": ""}, {"signature": "  "}, {"signature": 123}):
                with self.subTest(signature=signature):
                    api.return_value = {"order": order, "receipt": {"client_order_id": nonce, **signature}}
                    self.assertEqual(bind.main(), 1)
            self.assertIn("did not return a signed order receipt", err.getvalue())
            api.side_effect = IncompleteRead(b'{"order":')
            self.assertEqual(bind.main(), 1)
            self.assertIn("IncompleteRead", err.getvalue())
            write.assert_not_called()


class CalendarTests(unittest.TestCase):
    def test_exact_competition_sessions_and_utc_offsets(self):
        for day in range(21, 32):
            with self.subTest(day=day):
                session = live.session_for(date(2026, 12, day))
                if day not in (23, 24, 28, 29, 30):
                    self.assertIsNone(session)
                else:
                    self.assertEqual(session.opens.time(), time(9, 30))
                    self.assertEqual(session.closes.time(), time(13 if day == 24 else 16))
                    self.assertEqual(session.closes.astimezone(live.UTC).hour, 18 if day == 24 else 21)

    def test_entry_and_flatten_boundaries(self):
        for day, last_hour in [(23, 15), (24, 12)]:
            session = live.session_for(date(2026, 12, day))
            with self.subTest(day=day):
                self.assertFalse(session.allows_entry(et(day, 9, 34)))
                self.assertTrue(session.allows_entry(et(day, 9, 35)))
                self.assertTrue(session.allows_entry(et(day, last_hour, 34)))
                self.assertFalse(session.allows_entry(et(day, last_hour, 35)))
                self.assertFalse(session.must_flatten(et(day, last_hour, 47)))
                self.assertTrue(session.must_flatten(et(day, last_hour, 48)))
                self.assertTrue(session.must_flatten(et(day, last_hour, 59)))
                self.assertFalse(session.must_flatten(et(day, last_hour + 1)))
                self.assertFalse(session.is_open(et(day, last_hour + 1)))


class FeedAndStrategyTests(unittest.TestCase):
    @staticmethod
    def chart():
        timestamps = [int(et(23, 9, 30).timestamp()) + 300 * i for i in range(4)]
        column = [100, None, 102, 103]
        values = {key: column for key in ("open", "high", "low", "close")}
        values["volume"] = [1000, 1000, 2000, 3000]
        return {"chart": {"result": [{"timestamp": timestamps, "indicators": {"quote": [values]}}]}}

    def test_chart_parser_skips_null_and_mismatched_rows(self):
        data = self.chart()
        data["chart"]["result"][0]["indicators"]["quote"][0]["volume"].pop()
        bars = live.parse_chart(data)
        self.assertEqual([bar.close for bar in bars], [100, 102])
        self.assertEqual(bars[1].timestamp, et(23, 9, 40).astimezone(live.UTC))
        self.assertEqual(live.parse_chart({"chart": {"result": None, "error": {"code": "temporary"}}}), [])

    def test_feed_browser_agent_override_and_cache_on_failed_refresh(self):
        feed = live.PriceFeed("https://feed.example/chart/{symbol}?interval=5m")
        with patch.object(live, "urlopen") as request, patch.object(live, "sleep") as backoff:
            request.return_value = io.BytesIO(json.dumps(self.chart()).encode())
            bars = feed.bars("BRK/B", et(23, 9, 45))
            self.assertEqual([bar.close for bar in bars], [100, 102])
            self.assertEqual(feed.bars("BRK/B", et(23, 9, 46)), bars)
            self.assertEqual(request.call_count, 1)
            req = request.call_args.args[0]
            self.assertEqual(req.full_url, "https://feed.example/chart/BRK%2FB?interval=5m")
            self.assertTrue(req.get_header("User-agent").startswith("Mozilla/5.0"))
            self.assertEqual(request.call_args.kwargs["timeout"], 3)
            request.side_effect = TimeoutError
            with self.assertLogs(live.LOG, "WARNING"):
                self.assertEqual(feed.bars("BRK/B", et(23, 9, 51)), bars)
            self.assertEqual(request.call_count, 3)
            backoff.assert_called_once()

    def test_incomplete_chart_read_retries_and_uses_cached_bars(self):
        feed = live.PriceFeed()
        feed.cache["SPY"] = bars_for()
        with patch.object(live, "urlopen", side_effect=IncompleteRead(b'{"chart":')) as request, \
                patch.object(live, "sleep") as backoff, self.assertLogs(live.LOG, "WARNING"):
            self.assertEqual(feed.bars("SPY", et(23, 10)), feed.cache["SPY"])
            self.assertEqual(request.call_count, 2)
            backoff.assert_called_once()

    def test_yahoo_429_backoff_is_capped_and_keeps_cached_bars_available(self):
        feed = live.PriceFeed()
        feed.cache["SPY"] = bars_for()
        error = HTTPError(live.YAHOO_CHART, 429, "Too Many Requests", {"Retry-After": "1000"}, io.BytesIO())
        with patch.object(live, "urlopen", side_effect=error) as request, \
                patch.object(live, "monotonic", return_value=10) as timer, self.assertLogs(live.LOG, "WARNING"):
            self.assertEqual(feed.bars("SPY", et(23, 10)), feed.cache["SPY"])
            self.assertEqual(feed.retry_at, 130)
            timer.return_value = 129
            self.assertEqual(feed.bars("QQQ", et(23, 10)), [])
            self.assertEqual(request.call_count, 1)
            timer.return_value = 130
            request.side_effect = None
            request.return_value = io.BytesIO(json.dumps(self.chart()).encode())
            self.assertTrue(feed.bars("QQQ", et(23, 10)))
            self.assertEqual(request.call_count, 2)
        self.assertEqual(live.retry_after_seconds("17"), 17)

    def test_trend_entry_uses_current_session_metrics(self):
        session = live.session_for(date(2026, 12, 23))
        bars = bars_for()
        metric = live.metrics_for(bars, session, et(23, 10))
        self.assertEqual(metric.timestamp, et(23, 9, 55))
        self.assertAlmostEqual(metric.vwap, sum(bar.close for bar in bars[-6:]) / 6)
        self.assertGreater(metric.sigma, 0)
        self.assertGreater(metric.slope, 0)
        self.assertTrue(live.entry_signal("AAPL", metric, metric))
        self.assertFalse(live.entry_signal("AAPL", replace(metric, session_return=metric.session_return - 0.006), metric))
        self.assertFalse(live.entry_signal("AAPL", metric, replace(metric, timestamp=et(23, 9, 50))))

    def test_risk_off_rotates_to_defensive_or_cash(self):
        session = live.session_for(date(2026, 12, 23))
        bullish = live.metrics_for(bars_for(), session, et(23, 10))
        bearish = live.metrics_for(bars_for(falling=True), session, et(23, 10))
        self.assertTrue(bearish.risk_off)
        self.assertFalse(live.entry_signal("NVDA", bullish, bearish))
        self.assertTrue(live.entry_signal("TLT", bullish, bearish))
        self.assertTrue(live.entry_signal("GLD", bullish, bearish))
        self.assertFalse(live.entry_signal("GLD", bearish, bearish))
        self.assertFalse(live.entry_signal("TLT", bullish, None))

    def test_insufficient_stale_or_gapped_bars_have_no_signal(self):
        session = live.session_for(date(2026, 12, 23))
        bars = bars_for()
        self.assertIsNone(live.metrics_for(bars[-17:], session, et(23, 10)))
        self.assertIsNone(live.metrics_for(bars, session, et(23, 9, 40)))
        self.assertIsNone(live.metrics_for(bars, session, et(23, 10, 11)))
        self.assertIsNone(live.metrics_for(bars[:-2] + bars[-1:], session, et(23, 10)))

    def test_volatility_sizing_clamp_cash_and_gross_limits(self):
        def size(sigma, *, gross="0", cash="9000", green=False):
            return live.position_notional(D("10000"), sigma, D(gross), D(cash), D("0.12"), green)

        self.assertEqual(size(0.001), D("1200.00"))
        self.assertEqual(size(0.025), D("1000.00"))
        self.assertEqual(size(0.1), D("0"))
        self.assertEqual(size(0.001, gross="4400"), D("100.00"))
        self.assertEqual(size(0.001, cash="199.999"), D("199.99"))
        self.assertEqual(size(0.001, gross="4490.01"), D("0"))
        self.assertEqual(size(0.001, gross="2300", green=True), D("100.00"))

    def test_stop_trailing_activation_and_green_lock_thresholds(self):
        def exit_reason(price, *, peak="101", green=False):
            return live.exit_signal(D("100"), D(peak), D(price), None, green)

        self.assertEqual(exit_reason("99.50"), "stop loss")
        self.assertIsNone(exit_reason("100.60", peak="100.749"))
        self.assertEqual(exit_reason("100.44775", peak="100.75"), "trailing profit lock")
        self.assertIsNone(exit_reason("100.798"))
        self.assertEqual(exit_reason("100.798", green=True), "trailing profit lock")

    def test_signal_exit_and_qty_rounding(self):
        metric = live.metrics_for(bars_for(falling=True), live.session_for(date(2026, 12, 23)), et(23, 10))
        self.assertEqual(live.exit_signal(D("100"), D("100"), D("100"), metric, False), "trend exit")
        held = live.stock_positions([position(qty="10.120000")])["AAPL"]
        self.assertEqual(live.close_quantity(held), "10.12")
        self.assertEqual(live.close_quantity(held, D("-50"), D("100")), "0.5")
        self.assertEqual(live.close_quantity(held, D("-5000"), D("100")), "10.12")
        self.assertIsNone(live.close_quantity(held, D("0.00001"), D("100")))


class FakeVenue:
    def __init__(self, path):
        self.path = path
        self.calls = []
        self.posts = []
        self.cancellations = []
        self.rows = []
        self.orders = {}
        self.equity = "10000"
        self.clock = clock()
        self.post_error = None

    def __call__(self, path, payload=None):
        self.calls.append(path)
        if path == "/v1/account":
            return {"equity": self.equity, "cash": "9500", "buying_power": "20000"}
        if path == "/v1/positions":
            return {"items": self.rows}
        if path == "/v1/clock":
            return self.clock
        if path.startswith("/v1/orders?"):
            query = parse_qs(urlsplit(path).query)
            if query.get("status") == ["open"]:
                return {"items": [order for order in self.orders.values()
                                  if order["status"] in {"accepted", "partially_filled"}]}
            tag = query["client_order_id"][0]
            return {"items": [self.orders[tag]] if tag in self.orders else []}
        if path == "/v1/orders" and payload:
            tag = payload["client_order_id"]
            if live.State.load(self.path).seq < int(tag.rsplit(".", 1)[1]):
                raise AssertionError("Sequence was not persisted before the POST")
            self.posts.append(payload)
            if self.post_error:
                raise self.post_error
            order = {**payload, "status": "accepted", "id": f"ord-{tag}"}
            self.orders[tag] = order
            return {"order": order, "receipt": {}}
        raise AssertionError(f"Unexpected API request {path}")

    def cancel_order(self, order_id):
        self.cancellations.append(order_id)
        order = next(order for order in self.orders.values() if order["id"] == order_id)
        order["cancel_requested"] = True
        return order


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "state.json"
        self.now = et(23, 10)
        self.venue = FakeVenue(self.path)
        self.config = live.Config("", "abcd1234", self.path, ("AAPL", "AMD", "QQQ", "TLT", "GLD"))
        self.bot = self.make_bot()

    def make_bot(self, *, dry=False, once=False):
        bot = live.Bot(replace(self.config, dry_run=dry, once=once), live.State.load(self.path),
                       live.PriceFeed(), now=lambda: self.now)
        bot.api = self.venue
        bot.cancel_order = self.venue.cancel_order
        bot.feed.bars = lambda symbol, now: bars_for(day=now.day)
        return bot

    def test_early_close_flattens_all_stocks_without_price_data_and_ignores_crypto(self):
        self.now = et(24, 12, 48)
        self.venue.rows = [position(), position("SPY", "10"), position("SHORT", "-1.5"),
                           position("BTC-USD", "1", asset_class="crypto")]
        with patch.object(self.bot.feed, "bars", side_effect=AssertionError("price feed used during flatten")):
            self.bot.cycle()
        self.assertEqual([(p["symbol"], p["side"], p["qty"]) for p in self.venue.posts],
                         [("AAPL", "sell", "3.125"), ("SPY", "sell", "10"), ("SHORT", "buy", "1.5")])
        self.assertTrue(all(p["position_effect"] == "close" for p in self.venue.posts))
        self.assertNotIn("/v1/account", self.venue.calls)

    def test_market_calendar_and_stock_clock_both_gate_orders(self):
        self.now = et(25, 10)
        self.bot.cycle()
        self.assertEqual(self.venue.calls, [])
        self.now = et(24, 12, 48)
        self.venue.rows = [position()]
        for closed_clock in (clock(opens=False), clock(session="closed")):
            self.venue.clock = closed_clock
            with self.assertLogs(live.LOG, "WARNING"):
                self.bot.cycle()
        self.assertEqual(self.venue.posts, [])
        self.assertEqual(self.bot.state.seq, 0)

    def test_missing_stock_clock_fields_block_submissions(self):
        self.now = et(24, 12, 48)
        self.venue.rows = [position()]
        for field in ("open", "session", "takes_market_orders"):
            with self.subTest(field=field):
                self.venue.clock = clock()
                del self.venue.clock["classes"][1][field]
                with self.assertLogs(live.LOG, "WARNING"):
                    self.bot.cycle()
        self.assertEqual(self.venue.posts, [])
        self.assertEqual(self.bot.state.seq, 0)

    def test_malformed_stock_clock_blocks_orders_and_once_exits_cleanly(self):
        self.now = et(24, 12, 48)
        self.venue.rows = [position()]
        for classes in ([None], None, {"stock": clock()["classes"][1]}):
            with self.subTest(classes=classes), self.assertLogs(live.LOG, "WARNING") as output:
                self.venue.clock = {"classes": classes}
                self.assertEqual(self.make_bot(once=True).run(), 0)
                self.assertIn("Venue clock is closed", "\n".join(output.output))
        self.assertEqual(self.venue.posts, [])

    def test_urgent_cancel_then_flatten_late_fills(self):
        self.check_urgent_cancellation(et(23, 15, 48))

    def test_daily_halt_cancels_stock_buys_and_flattens_late_fills(self):
        self.check_urgent_cancellation(et(23, 11), halt=True)

    def check_urgent_cancellation(self, urgent_time, *, halt=False):
        session = live.session_for(self.now.date())
        for symbol in ("AAPL", "AMD"):
            self.assertTrue(self.bot.send(session, symbol, "buy", "100.00", "trend entry", entry=True))
        aapl = self.venue.orders["mf1.abcd1234.1"]
        amd = self.venue.orders["mf1.abcd1234.2"]
        self.venue.orders["bind"] = {"id": "ord-crypto", "asset_class": "crypto", "symbol": "BTC-USD",
                                    "side": "buy", "status": "accepted"}
        self.venue.orders["manual"] = {"id": "ord-manual", "asset_class": "stock", "symbol": "SPY",
                                      "side": "buy", "status": "partially_filled"}
        if halt:
            self.bot.state.update_day("2026-12-23", D("10000"))
            self.bot.save()
            self.venue.equity = "9945"

        def cancel_with_late_fill(order_id):
            result = self.venue.cancel_order(order_id)
            if order_id == aapl["id"]:
                aapl["status"] = "filled"
                self.venue.rows = [position("AAPL", "0.75"), position("BTC-USD", asset_class="crypto")]
            return result

        self.now = urgent_time
        with patch.object(self.bot, "cancel_order", side_effect=cancel_with_late_fill), \
                self.assertLogs(live.LOG, "INFO"):
            self.bot.cycle()
        self.assertCountEqual(self.venue.cancellations, [aapl["id"], amd["id"], "ord-manual"])
        self.assertEqual([(p["symbol"], p["qty"]) for p in self.venue.posts if p["side"] == "sell"],
                         [("AAPL", "0.75")])
        self.assertIn("AMD", live.State.load(self.path).pending)
        amd["status"] = "cancelled"
        self.venue.rows.clear()
        self.make_bot().cycle()
        self.assertEqual(live.State.load(self.path).pending, {})
        self.assertEqual(len(self.venue.cancellations), 3)

    def test_missing_accepted_close_retries_with_fresh_tag_and_held_quantity(self):
        self.now = et(23, 15, 48)
        self.venue.rows = [position()]
        self.bot.cycle()
        del self.venue.orders["mf1.abcd1234.1"]
        self.venue.rows = [position(qty="1.25")]
        with self.assertLogs(live.LOG, "WARNING"):
            self.make_bot().cycle()
        self.assertEqual([(p["client_order_id"], p["qty"]) for p in self.venue.posts],
                         [("mf1.abcd1234.1", "3.125"), ("mf1.abcd1234.2", "1.25")])
        self.assertEqual(live.State.load(self.path).seq, 2)

    def test_missing_accepted_close_with_confirmed_flat_clears_and_starts_cooldown(self):
        self.now = et(23, 15, 40)
        self.venue.rows = [position(mark="99")]
        self.bot.cycle()
        self.assertIn("AAPL", live.State.load(self.path).pending_closes)
        del self.venue.orders["mf1.abcd1234.1"]
        self.now = et(23, 15, 41)
        self.venue.rows = [position(qty="0")]
        restarted = self.make_bot()
        restarted.reconcile(live.session_for(self.now.date()))
        saved = live.State.load(self.path)
        self.assertNotIn("AAPL", saved.pending_closes)
        self.assertNotIn("AAPL", saved.entry_prices)
        self.assertNotIn("AAPL", saved.peak_prices)
        self.assertNotIn("AAPL", saved.exits)
        self.assertEqual(saved.cooldowns["AAPL"], et(23, 16, 11).isoformat())
        self.assertEqual(len(self.venue.posts), 1)

    def test_flatten_rechecks_delayed_fill_with_short_poll_interval(self):
        session = live.session_for(self.now.date())
        self.assertTrue(self.bot.send(session, "AAPL", "buy", "100.00", "trend entry", entry=True))
        buy = self.venue.orders["mf1.abcd1234.1"]
        self.bot.config = replace(self.bot.config, poll_seconds=60)
        self.now = et(23, 15, 48)
        intervals = []

        def advance(seconds):
            intervals.append(seconds)
            self.now += timedelta(seconds=seconds)
            if len(intervals) == 1:
                self.assertTrue(buy["cancel_requested"])
                self.assertEqual(len(self.venue.posts), 1)
                buy["status"] = "filled"
                self.venue.rows = [position(qty="0.75")]
            elif len(intervals) == 2:
                sell = self.venue.posts[-1]
                self.assertEqual((sell["symbol"], sell["side"], sell["qty"]), ("AAPL", "sell", "0.75"))
                self.venue.orders[sell["client_order_id"]]["status"] = "filled"
                self.venue.rows.clear()
            else:
                raise KeyboardInterrupt

        with patch.object(live, "sleep", side_effect=advance), self.assertLogs(live.LOG, "WARNING") as output:
            with self.assertRaises(KeyboardInterrupt):
                self.bot.run()
        self.assertEqual(intervals, [15, 15, 60])
        self.assertEqual(len(output.output), 2)
        self.assertIn("0 stock positions, 1 working or unconfirmed stock buys", output.output[0])
        self.assertIn("1 stock positions, 0 working or unconfirmed stock buys", output.output[1])

    def test_failed_pre_post_save_rolls_back_and_cannot_replay(self):
        self.now = et(23, 15, 48)
        session = live.session_for(self.now.date())
        self.venue.rows = [position()]
        with patch.object(live, "write_json_atomic", side_effect=OSError("disk unavailable")):
            with self.assertRaisesRegex(OSError, "disk unavailable"):
                self.bot.send(session, "AAPL", "sell", "3.125", "mandatory session close", entry=False)
        self.assertEqual(self.bot.state.seq, 0)
        self.assertEqual(self.bot.state.pending_closes, {})
        self.bot.reconcile(session)
        self.assertEqual(self.venue.posts, [])
        self.bot.cycle()
        self.assertEqual(self.venue.posts[0]["client_order_id"], "mf1.abcd1234.1")

    def test_reconcile_ignores_mismatched_filled_order_and_searches_entire_page(self):
        session = live.session_for(self.now.date())
        self.assertTrue(self.bot.send(session, "AAPL", "buy", "100.00", "trend entry", entry=True))
        working = self.venue.orders["mf1.abcd1234.1"]
        unrelated = {"client_order_id": "mf1.abcd1234.9", "status": "filled"}
        with patch.object(self.bot, "api", return_value={"items": [unrelated]}):
            self.bot.reconcile(session)
        self.assertIn("AAPL", self.bot.state.pending)
        with patch.object(self.bot, "api", return_value={"items": [unrelated, {**working, "status": "filled"}]}):
            self.bot.reconcile(session)
        self.assertNotIn("AAPL", self.bot.state.pending)

    def test_urgent_exits_refresh_held_stock_even_with_a_pending_buy(self):
        for symbol, now, mark, reason in (
            ("AAPL", et(23, 15, 40), "99", "stop loss"),
            ("AMD", et(23, 15, 48), "100", "mandatory session close"),
        ):
            with self.subTest(reason=reason):
                self.now = et(23, 10)
                self.bot = self.make_bot()
                session = live.session_for(self.now.date())
                self.assertTrue(self.bot.send(session, symbol, "buy", "100.00", "trend entry", entry=True))
                buy_tag = self.venue.posts[-1]["client_order_id"]
                self.now = now
                self.venue.rows = [position(symbol, "1.25", mark=mark),
                                   position("BTC-USD", "1", asset_class="crypto")]

                def refreshed_positions(api_path, payload=None):
                    result = self.venue(api_path, payload)
                    if api_path == "/v1/positions":
                        self.venue.rows = [position(symbol, "1.5", mark=mark),
                                           position("BTC-USD", "1", asset_class="crypto")]
                    return result

                restarted = self.make_bot()
                with patch.object(restarted, "api", side_effect=refreshed_positions), \
                        self.assertLogs(live.LOG, "INFO") as output:
                    restarted.cycle()
                self.assertIn(reason, "\n".join(output.output))
                sell = self.venue.posts[-1]
                self.assertEqual((sell["symbol"], sell["side"], sell["qty"], sell["asset_class"]),
                                 (symbol, "sell", "1.5", "stock"))
                saved = live.State.load(self.path)
                self.assertEqual(saved.pending[symbol]["payload"]["client_order_id"], buy_tag)
                self.assertEqual(saved.pending_closes[symbol]["payload"], sell)
                count = len(self.venue.posts)
                self.make_bot().cycle()
                self.assertEqual(len(self.venue.posts), count)
                self.venue.rows.clear()

    def test_high_volatility_skips_an_otherwise_eligible_entry(self):
        session = live.session_for(self.now.date())
        bullish = live.metrics_for(bars_for(), session, self.now)
        self.bot.enter_positions(session, {}, {"SPY": bullish, "AAPL": replace(bullish, sigma=0.1)},
                                 D("10000"), D("9500"), False)
        self.assertEqual(self.venue.posts, [])

    def test_entries_enforce_position_and_gross_caps_with_pending_orders(self):
        self.bot.cycle()
        self.assertEqual(len(self.venue.posts), 4)
        self.assertEqual(sum(D(post["notional"]) for post in self.venue.posts), D("4500.00"))
        self.assertTrue(all(post["notional"].endswith(".00") for post in self.venue.posts))
        restarted = self.make_bot()
        restarted.cycle()
        self.assertEqual(len(self.venue.posts), 4)
        self.assertEqual(restarted.state.seq, 4)

    def test_stop_loss_latches_a_thirty_minute_cooldown_after_fill(self):
        self.venue.rows = [position(mark="99.50")]
        self.bot.cycle()
        sell = self.venue.posts[0]
        self.assertEqual((sell["side"], sell["qty"]), ("sell", "3.125"))
        self.venue.orders[sell["client_order_id"]]["status"] = "filled"
        self.venue.rows.clear()
        self.now = et(23, 10, 1)
        self.make_bot().cycle()
        self.assertEqual(live.State.load(self.path).cooldowns["AAPL"], et(23, 10, 31).isoformat())
        self.assertFalse(any(post["symbol"] == "AAPL" and post["side"] == "buy" for post in self.venue.posts))

    def test_daily_loss_flattens_and_halt_survives_restart_and_recovery(self):
        self.venue.rows = [position(), position("BTC-USD", asset_class="crypto")]
        self.now = et(23, 15, 40)
        self.bot.cycle()
        self.assertEqual(live.State.load(self.path).day_start_equity, "10000")
        self.venue.equity = "9945"
        with self.assertLogs(live.LOG, "WARNING"):
            self.bot.cycle()
        self.assertEqual(live.State.load(self.path).halted_date, "2026-12-23")
        self.assertEqual([p["symbol"] for p in self.venue.posts], ["AAPL"])
        self.venue.orders[self.venue.posts[0]["client_order_id"]]["status"] = "filled"
        self.venue.rows.pop(0)
        self.venue.equity = "10100"
        self.now = et(23, 15, 42)
        self.make_bot().cycle()
        self.assertEqual(len(self.venue.posts), 1)
        self.now = et(24, 9, 32)
        self.make_bot().cycle()
        self.assertEqual(live.State.load(self.path).day_start_equity, "10100")
        self.assertEqual(live.State.load(self.path).session_date, "2026-12-24")

    def test_daily_green_lock_persists_through_a_pullback(self):
        state = self.bot.state
        state.update_day("2026-12-23", D("10000"))
        state.update_day("2026-12-23", D("10125"))
        self.bot.save()
        self.venue.equity = "10100"
        self.make_bot().cycle()
        saved = live.State.load(self.path)
        self.assertEqual(saved.green_date, "2026-12-23")
        self.assertEqual(saved.day_peak_equity, "10125")
        saved.update_day("2026-12-24", D("10025"))
        self.assertEqual(saved.day_peak_equity, "10025")
        self.assertEqual(sum(D(post["notional"]) for post in self.venue.posts), D("2424.00"))

    def test_order_tags_survive_restart_and_partial_exit_retries_with_new_sequence(self):
        self.now = et(23, 15, 48)
        self.venue.rows = [position()]
        self.bot.cycle()
        self.make_bot().cycle()
        self.assertEqual(len(self.venue.posts), 1)
        self.venue.orders["mf1.abcd1234.1"].update(status="cancelled", reason="volume_cap")
        self.venue.rows = [position(qty="0.8125")]
        self.make_bot().cycle()
        self.assertEqual([p["client_order_id"] for p in self.venue.posts], ["mf1.abcd1234.1", "mf1.abcd1234.2"])
        self.assertEqual([p["qty"] for p in self.venue.posts], ["3.125", "0.8125"])
        for payload in self.venue.posts:
            self.assertEqual((payload["asset_class"], payload["type"], payload["time_in_force"]),
                             ("stock", "market", "day"))
        self.assertEqual(live.State.load(self.path).seq, 2)

    def test_ambiguous_exit_retries_with_identical_payload(self):
        self.now = et(23, 15, 48)
        self.venue.rows = [position()]
        self.venue.post_error = TimeoutError()
        with self.assertLogs(live.LOG, "WARNING"):
            self.bot.cycle()
        self.venue.post_error = None
        self.make_bot().cycle()
        self.assertEqual(self.venue.posts, [self.venue.posts[0], self.venue.posts[0]])
        self.assertEqual(live.State.load(self.path).seq, 1)

    def test_dry_run_logs_without_posting_or_writing_live_state(self):
        dry_bot = self.make_bot(dry=True, once=True)
        with self.assertLogs(live.LOG, "INFO") as output:
            self.assertEqual(dry_bot.run(), 0)
        self.assertIn("DRY_RUN", "\n".join(output.output))
        self.assertEqual(self.venue.posts, [])
        self.assertFalse(self.path.exists())

    def test_http_errors_are_redacted_truncated_and_daemon_continues(self):
        body = b"example " + b"a" * 400 + b" hidden tail"
        error = HTTPError("https://api.predicted.gg/v1/account", 503, "Unavailable", {}, io.BytesIO(body))
        self.bot.config = replace(self.config, api_key="example")
        with patch.object(self.bot, "cycle", side_effect=[error, KeyboardInterrupt]), patch.object(live, "sleep"), \
                self.assertLogs(live.LOG, "WARNING") as output:
            with self.assertRaises(KeyboardInterrupt):
                self.bot.run()
        line = output.output[0]
        self.assertIn("HTTP 503 [redacted]", line)
        self.assertNotIn("example", line)
        self.assertNotIn("hidden tail", line)

    def test_daemon_continues_after_truncated_http_body(self):
        with patch.object(self.bot, "cycle", side_effect=[IncompleteRead(b'{"items":'), None, KeyboardInterrupt]) as cycle, \
                patch.object(live, "sleep") as poll, self.assertLogs(live.LOG, "WARNING") as output:
            with self.assertRaises(KeyboardInterrupt):
                self.bot.run()
        self.assertEqual(cycle.call_count, 3)
        self.assertEqual(poll.call_count, 2)
        self.assertIn("IncompleteRead", output.output[0])

    def test_live_state_file_allows_only_one_writer(self):
        with live.state_lock(self.path):
            with self.assertRaisesRegex(OSError, "Could not lock"):
                with live.state_lock(self.path):
                    self.fail("Second writer acquired the state lock")
        with live.state_lock(self.path):
            pass


if __name__ == "__main__":
    unittest.main()
