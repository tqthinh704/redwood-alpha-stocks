"""Redwood Alpha Desk's local, long-only predicted.gg paper-trading bot."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import json
import logging
import math
import os
from pathlib import Path
import re
import statistics
import sys
from threading import Lock
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, build_opener, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if __package__:
    from .bind import API_URL, USER_AGENT, NoRedirect, api_json, describe_http_error, required_env, unwrap_order_accepted, write_json_atomic
else:
    from bind import API_URL, USER_AGENT, NoRedirect, api_json, describe_http_error, required_env, unwrap_order_accepted, write_json_atomic


LOG = logging.getLogger("redwood")
UTC = timezone.utc
EST = timezone(timedelta(hours=-5), "EST")
try:
    NY = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:
    NY = EST

SESSION_DATES = {date(2026, 12, day) for day in (23, 24, 28, 29, 30)}
EARLY_CLOSE = date(2026, 12, 24)
BAR_INTERVAL = timedelta(minutes=5)
MAX_BAR_AGE = timedelta(minutes=10)
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=5m&range=5d"
BROWSER_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
DEFAULT_SYMBOLS = "SPY,QQQ,NVDA,AAPL,MSFT,META,AMZN,GOOGL,AMD,TLT,GLD"
DEFENSIVE = {"TLT", "GLD"}
GAMMA = 10
MAX_POSITIONS = 4
MIN_POSITION_FRAC = Decimal("0.03")
DEFAULT_MAX_POSITION_FRAC = Decimal("0.12")
MAX_GROSS = Decimal("0.45")
GREEN_GROSS = Decimal("0.24")
MIN_ORDER = Decimal("10.00")
CENT = Decimal("0.01")
MICRO_SHARE = Decimal("0.000001")
ZERO = Decimal(0)
FINAL_STATUSES = {"filled", "cancelled", "rejected", "expired"}
REQUEST_ERRORS = (URLError, OSError, TimeoutError, HTTPException, ValueError)


@dataclass(frozen=True)
class Session:
    opens: datetime
    closes: datetime

    def is_open(self, now: datetime) -> bool:
        return self.opens <= now < self.closes

    def allows_entry(self, now: datetime) -> bool:
        return self.opens + BAR_INTERVAL <= now < self.closes - timedelta(minutes=25)

    def must_flatten(self, now: datetime) -> bool:
        return self.closes - timedelta(minutes=12) <= now < self.closes


def session_for(day: date) -> Session | None:
    if day not in SESSION_DATES:
        return None
    close = time(13) if day == EARLY_CLOSE else time(16)
    return Session(datetime.combine(day, time(9, 30), NY), datetime.combine(day, close, NY))


def regular_bar(timestamp: datetime) -> bool:
    """Allow preceding NYSE sessions to warm up the EMAs."""
    local = timestamp.astimezone(NY)
    if local.weekday() >= 5 or local.date() == date(2026, 12, 25):
        return False
    close = time(13) if local.date() == EARLY_CLOSE else time(16)
    return time(9, 30) <= local.time() < close


@dataclass(frozen=True)
class Bar:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


def parse_chart(document: dict) -> list[Bar]:
    try:
        chart = document["chart"]
        if chart.get("error"):
            return []
        result = chart["result"][0]
        quotes = result["indicators"]["quote"][0]
        timestamps = result["timestamp"]
    except (AttributeError, KeyError, IndexError, TypeError):
        return []
    if not isinstance(timestamps, list) or not isinstance(quotes, dict):
        return []
    columns = [quotes.get(name) for name in ("open", "high", "low", "close", "volume")]
    if not all(isinstance(column, list) for column in columns):
        return []

    bars = {}
    for index, stamp in enumerate(timestamps):
        try:
            timestamp = datetime.fromtimestamp(float(stamp), UTC)
            prices = [float(column[index]) for column in columns]
        except (IndexError, TypeError, ValueError, OverflowError, OSError):
            continue
        *ohlc, volume = prices
        if all(math.isfinite(price) and price > 0 for price in ohlc) and math.isfinite(volume) and volume >= 0:
            bars[timestamp] = Bar(timestamp, *ohlc, volume)
    return [bars[stamp] for stamp in sorted(bars)]


def retry_after_seconds(value: str) -> float:
    if value.isascii() and value.isdecimal():
        digits = value.lstrip("0") or "0"
        return 120.0 if len(digits) > 3 else float(min(int(digits), 120))
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0, min(120, (when - datetime.now(UTC)).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return 2.0


class PriceFeed:
    def __init__(self, url_template: str = YAHOO_CHART):
        self.url_template = url_template
        self.cache: dict[str, list[Bar]] = {}
        self.checked_slot: dict[str, int] = {}
        self.retry_at = 0.0
        self.backoff_lock = Lock()

    def bars(self, symbol: str, now: datetime) -> list[Bar]:
        cached = self.cache.get(symbol, [])
        slot = int(now.timestamp()) // int(BAR_INTERVAL.total_seconds())
        if cached and self.checked_slot.get(symbol) == slot:
            return cached

        url = self.url_template.replace("{symbol}", quote(symbol, safe=""))
        user_agent = USER_AGENT if urlsplit(url).hostname == "api.predicted.gg" else BROWSER_USER_AGENT
        request = Request(url, headers={"User-Agent": user_agent, "Accept": "application/json"})
        for attempt in range(2):
            if monotonic() < self.retry_at:
                return cached
            try:
                with urlopen(request, timeout=3) as response:
                    bars = parse_chart(json.load(response))
                # Storing only completed bars keeps the newest candle from freezing in the cache.
                completed = [bar for bar in bars if bar.timestamp + BAR_INTERVAL <= now and regular_bar(bar.timestamp)]
                if completed:
                    merged = {bar.timestamp: bar for bar in (*cached, *completed)}
                    self.cache[symbol] = [merged[stamp] for stamp in sorted(merged)[-600:]]
                    if int(self.cache[symbol][-1].timestamp.timestamp()) // 300 == slot - 1:
                        self.checked_slot[symbol] = slot
                    return self.cache[symbol]
                raise ValueError("no complete regular-session bars")
            except HTTPError as exc:
                reason = f"HTTP {exc.code}"
                if exc.code == 429:
                    delay = retry_after_seconds(exc.headers.get("Retry-After", "") if exc.headers else "")
                    with self.backoff_lock:
                        self.retry_at = max(self.retry_at, monotonic() + delay)
                    exc.close()
                    LOG.warning("%s chart rate limited for %.1fs", symbol, delay)
                    return cached
                exc.close()
            except REQUEST_ERRORS as exc:
                reason = str(exc)
            if attempt == 0:
                sleep(0.35)
        LOG.warning("%s chart unavailable (%s)", symbol, reason)
        return cached


def ema(values: list[float], period: int) -> float:
    value = statistics.mean(values[:period])
    alpha = 2 / (period + 1)
    for close in values[period:]:
        value += alpha * (close - value)
    return value


@dataclass(frozen=True)
class Metrics:
    timestamp: datetime
    close: float
    fast: float
    slow: float
    vwap: float
    sigma: float
    slope: float
    session_return: float

    @property
    def risk_off(self) -> bool:
        return self.close < self.vwap and self.fast < self.slow

    @property
    def rank_score(self) -> float:
        return self.slope - (GAMMA / 2) * self.sigma ** 2


def metrics_for(bars: list[Bar], session: Session, now: datetime) -> Metrics | None:
    completed = [bar for bar in bars if regular_bar(bar.timestamp) and
                 bar.timestamp + BAR_INTERVAL <= min(now, session.closes)]
    intraday = [bar for bar in completed if bar.timestamp >= session.opens]
    if len(completed) < 18 or len(intraday) < 3:
        return None
    last = intraday[-1]
    if now - (last.timestamp + BAR_INTERVAL) > MAX_BAR_AGE:
        return None
    if last.timestamp - intraday[-3].timestamp != 2 * BAR_INTERVAL:
        return None
    volume = sum(bar.volume for bar in intraday)
    if volume <= 0:
        return None
    vwap = sum((bar.high + bar.low + bar.close) / 3 * bar.volume for bar in intraday) / volume
    closes = [bar.close for bar in completed[-78:]]
    recent = completed[-19:]
    pairs = zip(recent, recent[1:])
    returns = [right.close / left.close - 1 for left, right in pairs
               if right.timestamp - left.timestamp == BAR_INTERVAL]
    return Metrics(last.timestamp, last.close, ema(closes, 6), ema(closes, 18), vwap,
                   statistics.pstdev(returns) if len(returns) >= 2 else 0.0,
                   (last.close / intraday[-3].close - 1) / 2,
                   last.close / intraday[0].open - 1)


def entry_signal(symbol: str, metric: Metrics, benchmark: Metrics | None) -> bool:
    if not (metric.close > metric.vwap and metric.fast > metric.slow and metric.slope > 0):
        return False
    if benchmark is None or metric.timestamp != benchmark.timestamp:
        return False
    return symbol in DEFENSIVE or (not benchmark.risk_off and
                                   metric.session_return >= benchmark.session_return - 0.005)


def decimal_value(value) -> Decimal:
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("invalid decimal in configuration or venue response") from exc
    if not amount.is_finite():
        raise ValueError("non-finite decimal in configuration or venue response")
    return amount


@dataclass(frozen=True)
class Position:
    symbol: str
    qty: Decimal
    average: Decimal
    mark: Decimal | None
    gross: Decimal


def stock_positions(rows: list[dict]) -> dict[str, Position]:
    if not isinstance(rows, list):
        raise ValueError("Malformed positions list")
    positions = {}
    for row in rows:
        if row.get("asset_class") != "stock":
            continue
        qty = decimal_value(row["qty"])
        if not qty:
            continue
        average = decimal_value(row["avg_cost"])
        mark = decimal_value(row["mark_price"]) if row.get("mark_price") is not None else None
        if average <= 0 or (mark is not None and mark <= 0):
            raise ValueError("stock position has a nonpositive price")
        value = row.get("market_value")
        gross = abs(decimal_value(value)) if value is not None else abs(qty) * (mark or average)
        symbol = row["symbol"]
        positions[symbol] = Position(symbol, qty, average, mark, gross)
    return positions


@dataclass
class State:
    seq: int = 0
    session_date: str = ""
    day_start_equity: str | None = None
    day_peak_equity: str | None = None
    entry_prices: dict[str, str] = field(default_factory=dict)
    peak_prices: dict[str, str] = field(default_factory=dict)
    cooldowns: dict[str, str] = field(default_factory=dict)
    halted_date: str = ""
    green_date: str = ""
    pending: dict[str, dict] = field(default_factory=dict)
    pending_closes: dict[str, dict] = field(default_factory=dict)
    exits: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "State":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        if not isinstance(data, dict):
            raise ValueError("STATE_FILE must contain a JSON object")
        state = cls(**data)
        if type(state.seq) is not int or state.seq < 0:
            raise ValueError("STATE_FILE has an invalid order sequence")
        for symbol, pending in list(state.pending.items()):
            if pending["payload"].get("position_effect") == "close":
                state.pending_closes[symbol] = state.pending.pop(symbol)
        return state

    def update_day(self, day: str, equity: Decimal) -> None:
        if self.session_date != day:
            self.session_date = day
            self.day_start_equity = None
            self.day_peak_equity = None
        peak = max(equity, decimal_value(self.day_peak_equity or self.day_start_equity or equity))
        self.day_peak_equity = str(peak)
        if self.day_start_equity is None and equity > 0:
            self.day_start_equity = str(equity)
        if equity <= 0:
            self.halted_date = day
            return
        baseline = decimal_value(self.day_start_equity)
        if equity <= baseline * Decimal("0.9945"):
            self.halted_date = day
        if peak >= baseline * Decimal("1.0125"):
            self.green_date = day


@contextmanager
def state_lock(path: Path):
    """Hold a process lock for a live writer, including while it submits orders."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise OSError(f"Could not lock {path}: another bot may be using it") from exc
        yield


def exit_signal(entry: Decimal, peak: Decimal, price: Decimal,
                metric: Metrics | None, green: bool) -> str | None:
    if price <= entry * Decimal("0.995"):
        return "stop loss"
    trail = Decimal("0.002") if green else Decimal("0.003")
    if peak >= entry * Decimal("1.0075") and price <= peak * (1 - trail):
        return "trailing profit lock"
    if metric is not None and metric.close < metric.vwap * 0.999 and metric.fast < metric.slow:
        return "trend exit"
    return None


def position_notional(equity: Decimal, sigma: float, gross: Decimal, cash: Decimal,
                      max_fraction: Decimal, green: bool) -> Decimal:
    if equity <= 0:
        return ZERO
    risk_fraction = Decimal("0.0025") / max(Decimal("0.0001"), decimal_value(sigma))
    if risk_fraction < MIN_POSITION_FRAC:
        return ZERO
    target = equity * min(max_fraction, risk_fraction)
    room = equity * (GREEN_GROSS if green else MAX_GROSS) - gross
    amount = min(target, room, cash).quantize(CENT, rounding=ROUND_DOWN)
    return amount if amount >= MIN_ORDER else ZERO


def close_quantity(position: Position, delta: Decimal | None = None,
                   price: Decimal | None = None) -> str | None:
    qty = abs(position.qty)
    if delta is not None and price is not None and price > 0:
        qty = min(qty, abs(delta) / price)
    qty = qty.quantize(MICRO_SHARE, rounding=ROUND_DOWN)
    return format(qty, "f").rstrip("0").rstrip(".") if qty > 0 else None


def stock_is_open(clock: dict) -> bool:
    classes = clock.get("classes")
    return isinstance(classes, list) and any(
        isinstance(item, dict) and item.get("asset_class") == "stock" and item.get("open") is True
        and item.get("session") == "regular" and item.get("takes_market_orders") is True
        for item in classes
    )


def working_stock_buy(order: dict) -> bool:
    return (order.get("asset_class") == "stock" and order.get("side") == "buy"
            and order.get("symbol") != "BTC-USD" and order.get("position_effect") != "close")


def remember_acceptance(pending: dict, order: dict) -> None:
    pending["accepted"] = True
    if working_stock_buy(order) and isinstance(order.get("id"), str) and order["id"]:
        pending["order_id"] = order["id"]
        pending["cancel_requested"] = order.get("cancel_requested") is True


@dataclass(frozen=True)
class Config:
    api_key: str = field(repr=False)
    commit8: str
    state_file: Path
    symbols: tuple[str, ...]
    max_position_frac: Decimal = DEFAULT_MAX_POSITION_FRAC
    poll_seconds: int = 15
    once: bool = False
    dry_run: bool = False

    @classmethod
    def from_env(cls) -> "Config":
        api_key = required_env("CT_API_KEY")
        commit8 = required_env("RACE_COMMIT8")
        if not re.fullmatch(r"[0-9a-fA-F]{8}", commit8):
            raise ValueError("RACE_COMMIT8 must be exactly eight hexadecimal characters")
        raw_symbols = os.environ.get("TRADE_SYMBOLS", DEFAULT_SYMBOLS)
        symbols = tuple(dict.fromkeys(s.strip().upper() for s in raw_symbols.split(",") if s.strip()))
        fraction = decimal_value(os.environ.get("MAX_POSITION_FRAC", DEFAULT_MAX_POSITION_FRAC))
        if not MIN_POSITION_FRAC <= fraction <= MAX_GROSS:
            raise ValueError("MAX_POSITION_FRAC must be between 0.03 and 0.45")
        poll = int(os.environ.get("POLL_INTERVAL_SEC", "15"))
        if poll < 1 or poll > 60:
            raise ValueError("POLL_INTERVAL_SEC must be between 1 and 60")
        return cls(api_key, commit8.lower(), Path(os.environ.get("STATE_FILE", "bot-state.json")),
                   symbols, fraction, poll, os.environ.get("ONCE") == "1", os.environ.get("DRY_RUN") == "1")


class Bot:
    def __init__(self, config: Config, state: State, feed: PriceFeed,
                 now=lambda: datetime.now(UTC)):
        self.config = config
        self.state = state
        self.feed = feed
        self.now = now
        self.saved_state = asdict(state)
        self.urgent_unresolved = False

    def api(self, path: str, payload: dict | None = None) -> dict:
        return api_json(self.config.api_key, path, payload)

    def save(self) -> None:
        if self.config.dry_run:
            return
        data = asdict(self.state)
        if data != self.saved_state:
            write_json_atomic(self.config.state_file, data)
            self.saved_state = data

    def allowed_to_send(self, session: Session, entry: bool) -> bool:
        window = session.allows_entry if entry else session.is_open
        if not window(self.now()):
            return False
        if not stock_is_open(self.api("/v1/clock")):
            LOG.warning("Venue clock is closed to regular stock market orders")
            return False
        return window(self.now())

    def post_pending(self, symbol: str, orders: dict[str, dict]) -> None:
        pending = orders[symbol]
        payload = pending["payload"]
        try:
            accepted = unwrap_order_accepted(self.api("/v1/orders", payload))
            order = accepted["order"]
            if order.get("client_order_id") != payload["client_order_id"]:
                raise ValueError("accepted order ID does not match the request")
            remember_acceptance(pending, order)
            LOG.info("%s %s accepted (%s)", payload["side"], symbol, payload["client_order_id"])
        except HTTPError as exc:
            LOG.warning("%s %s: %s", payload["side"], symbol, describe_http_error(exc, self.config.api_key))
            if 400 <= exc.code < 500 and exc.code not in (408, 409):
                del orders[symbol]
        except REQUEST_ERRORS as exc:
            LOG.warning("Order outcome for %s needs reconciliation (%s)", symbol, type(exc).__name__)
        self.save()

    def reconcile(self, session: Session) -> None:
        day = session.opens.date().isoformat()
        pending_orders = [(symbol, pending, book)
                          for book in (self.state.pending, self.state.pending_closes)
                          for symbol, pending in book.items()]
        held_stocks = None
        for symbol, pending, book in pending_orders:
            payload = pending["payload"]
            if payload.get("asset_class") != "stock":
                raise ValueError("STATE_FILE contains a non-stock pending order")
            query = urlencode({"client_order_id": payload["client_order_id"]})
            try:
                orders = self.api(f"/v1/orders?{query}")["items"]
                if not isinstance(orders, list) or any(not isinstance(item, dict) for item in orders):
                    raise ValueError("Malformed order lookup")
                order = next((item for item in orders
                              if item.get("client_order_id") == payload["client_order_id"]), None)
                if order is not None:
                    if order.get("status") in FINAL_STATUSES:
                        del book[symbol]
                        if order["status"] != "filled":
                            LOG.info("%s %s %s (%s)", payload["side"], symbol, order["status"],
                                     order.get("reason", "no reason returned"))
                    else:
                        remember_acceptance(pending, order)
                elif pending["date"] != day:
                    del book[symbol]
                elif book is self.state.pending_closes:
                    if pending["accepted"]:
                        if held_stocks is None:
                            held_stocks = stock_positions(self.api("/v1/positions")["items"])
                        if symbol in held_stocks:
                            LOG.warning("Accepted close for %s missing from order lookup", symbol)
                        del book[symbol]
                    elif not self.config.dry_run and self.allowed_to_send(session, entry=False):
                        # Replay the same ID when the original submission outcome is unknown.
                        self.post_pending(symbol, book)
            except HTTPError as exc:
                LOG.warning("Reconciling %s: %s", symbol, describe_http_error(exc, self.config.api_key))
            except (REQUEST_ERRORS + (KeyError, TypeError)) as exc:
                LOG.warning("Could not reconcile %s (%s)", symbol, type(exc).__name__)
        if held_stocks is not None:
            self.sync_positions(held_stocks, self.now())
        self.save()

    def send(self, session: Session, symbol: str, side: str, amount: str,
             reason: str, *, entry: bool) -> bool:
        if symbol in self.state.pending_closes or (entry and symbol in self.state.pending):
            return False
        try:
            if not self.allowed_to_send(session, entry):
                return False
        except HTTPError as exc:
            LOG.warning("Stock clock: %s", describe_http_error(exc, self.config.api_key))
            return False
        except REQUEST_ERRORS as exc:
            LOG.warning("Stock clock unavailable (%s)", type(exc).__name__)
            return False
        previous_seq = self.state.seq
        self.state.seq += 1
        tag = f"mf1.{self.config.commit8}.{self.state.seq}"
        amount_key = "notional" if entry else "qty"
        payload = {"symbol": symbol, "asset_class": "stock", "side": side, "type": "market",
                   "time_in_force": "day", "client_order_id": tag, amount_key: amount}
        if not entry:
            payload["position_effect"] = "close"
        if self.config.dry_run:
            LOG.info("DRY_RUN %s (%s)", payload, reason)
        else:
            book = self.state.pending if entry else self.state.pending_closes
            book[symbol] = {"payload": payload, "date": session.opens.date().isoformat(), "accepted": False}
            try:
                self.save()
            except Exception:
                del book[symbol]
                self.state.seq = previous_seq
                raise
            LOG.info("Submitting %s %s %s=%s (%s)", side, symbol, amount_key, amount, reason)
            self.post_pending(symbol, book)
        return True

    def cancel_order(self, order_id: str) -> dict:
        url = f"{API_URL}/v1/orders/{quote(order_id, safe='')}"
        headers = {"Authorization": f"Bearer {self.config.api_key}", "User-Agent": USER_AGENT,
                   "Accept": "application/json"}
        request = Request(url, headers=headers, method="DELETE")
        with build_opener(NoRedirect()).open(request, timeout=4) as response:
            return json.load(response)

    def working_buys(self) -> list[dict]:
        orders = self.api("/v1/orders?status=open&limit=500")["items"]
        if not isinstance(orders, list):
            raise ValueError("Malformed open orders list")
        return [order for order in orders if isinstance(order, dict) and working_stock_buy(order)
                and order.get("status") in {"accepted", "partially_filled"}]

    def cancel_working_buys(self) -> None:
        if self.config.dry_run:
            return
        known = {pending["order_id"]: pending.get("cancel_requested", False)
                 for pending in self.state.pending.values()
                 if pending.get("order_id") and working_stock_buy(pending["payload"])}
        try:
            known.update({order["id"]: order.get("cancel_requested") is True
                          for order in self.working_buys()
                          if isinstance(order.get("id"), str) and order["id"]})
        except HTTPError as exc:
            LOG.warning("Listing buys for cancellation: %s", describe_http_error(exc, self.config.api_key))
        except (REQUEST_ERRORS + (KeyError, TypeError)) as exc:
            LOG.warning("Could not list buys for cancellation (%s)", type(exc).__name__)
        for order_id, cancellation_requested in known.items():
            if cancellation_requested:
                continue
            try:
                order = self.cancel_order(order_id)
                if isinstance(order, dict) and order.get("id") == order_id and working_stock_buy(order):
                    symbol = order.get("symbol")
                    pending = self.state.pending.get(symbol)
                    if pending and order.get("client_order_id") == pending["payload"]["client_order_id"]:
                        if order.get("status") in FINAL_STATUSES:
                            del self.state.pending[symbol]
                        else:
                            remember_acceptance(pending, order)
                LOG.info("Requested cancellation for stock buy %s", order_id)
            except HTTPError as exc:
                LOG.warning("Cancelling stock buy %s: %s", order_id,
                            describe_http_error(exc, self.config.api_key))
            except REQUEST_ERRORS as exc:
                LOG.warning("Could not cancel stock buy %s (%s)", order_id, type(exc).__name__)

    def flatten(self, session: Session, reason: str) -> None:
        self.urgent_unresolved = True
        self.cancel_working_buys()
        # The venue can fill buys until cancellation takes effect.
        positions = stock_positions(self.api("/v1/positions")["items"])
        self.sync_positions(positions, self.now())
        self.save()
        for position in positions.values():
            self.close(session, position, reason)

        try:
            remaining = stock_positions(self.api("/v1/positions")["items"])
            working = self.working_buys()
        except HTTPError as exc:
            LOG.warning("Urgent liquidation unresolved (%s): verification failed with %s",
                        reason, describe_http_error(exc, self.config.api_key))
            return
        except (REQUEST_ERRORS + (AttributeError, KeyError, TypeError)) as exc:
            LOG.warning("Urgent liquidation unresolved (%s): verification failed (%s)", reason, type(exc).__name__)
            return
        buy_tags = {order.get("client_order_id") or order.get("id") for order in working}
        buy_tags.update(pending["payload"]["client_order_id"] for pending in self.state.pending.values()
                        if working_stock_buy(pending["payload"]))
        self.urgent_unresolved = bool(remaining or buy_tags)
        if self.urgent_unresolved:
            LOG.warning("Urgent liquidation unresolved (%s): %d stock positions, %d working or unconfirmed stock buys",
                        reason, len(remaining), len(buy_tags))

    def close(self, session: Session, position: Position, reason: str) -> bool:
        symbol = position.symbol
        if symbol in self.state.pending_closes:
            return False
        if symbol in self.state.pending:
            # A working buy may have filled since the cycle took its positions snapshot.
            try:
                positions = stock_positions(self.api("/v1/positions")["items"])
            except HTTPError as exc:
                LOG.warning("Refreshing %s for exit: %s", symbol, describe_http_error(exc, self.config.api_key))
                return False
            except (REQUEST_ERRORS + (KeyError, TypeError)) as exc:
                LOG.warning("Could not refresh %s for exit (%s)", symbol, type(exc).__name__)
                return False
            position = positions.get(symbol)
            if position is None:
                return False
        qty = close_quantity(position)
        if qty is None:
            LOG.warning("%s quantity %s is below the six-decimal order precision", position.symbol, position.qty)
            return False
        side = "sell" if position.qty > 0 else "buy"
        return self.send(session, position.symbol, side, qty, reason, entry=False)

    def sync_positions(self, positions: dict[str, Position], now: datetime) -> None:
        for symbol in self.state.entry_prices.keys() - positions.keys():
            del self.state.entry_prices[symbol]
            self.state.peak_prices.pop(symbol, None)
        completed_exits = self.state.exits.keys() - positions.keys() - self.state.pending.keys()
        for symbol in completed_exits - self.state.pending_closes.keys():
            if self.state.exits.pop(symbol) == "stop loss":
                self.state.cooldowns[symbol] = (now + timedelta(minutes=30)).isoformat()
        self.state.cooldowns = {symbol: until for symbol, until in self.state.cooldowns.items()
                                if datetime.fromisoformat(until) > now}

    def exit_positions(self, session: Session, positions: dict[str, Position],
                       metrics: dict[str, Metrics], green: bool, attempted: set[str]) -> None:
        benchmark = metrics.get("SPY")
        for symbol, position in positions.items():
            if symbol in attempted:
                continue
            metric = metrics.get(symbol)
            price = position.mark
            if price is None and metric is not None:
                price = decimal_value(metric.close)
            entry = position.average
            self.state.entry_prices[symbol] = str(entry)
            peak = max(decimal_value(self.state.peak_prices.get(symbol, entry)), price or entry)
            self.state.peak_prices[symbol] = str(peak)
            reason = self.state.exits.get(symbol)
            if reason is None and position.qty < 0:
                reason = "close existing short"
            if reason is None and price is not None:
                reason = exit_signal(entry, peak, price, metric, green)
            if reason is None and benchmark and benchmark.risk_off and symbol not in DEFENSIVE:
                reason = "SPY risk-off rotation"
            if reason:
                self.state.exits[symbol] = reason
                self.save()
                attempted.add(symbol)
                self.close(session, position, reason)

    def read_metrics(self, symbols: set[str], session: Session) -> dict[str, Metrics]:
        now = self.now()
        ordered = sorted(symbols)
        with ThreadPoolExecutor(max_workers=min(12, len(ordered))) as executor:
            data = list(executor.map(lambda symbol: self.feed.bars(symbol, now), ordered))
        return {symbol: metric for symbol, bars in zip(ordered, data)
                if (metric := metrics_for(bars, session, self.now())) is not None}

    def enter_positions(self, session: Session, positions: dict[str, Position],
                        metrics: dict[str, Metrics], equity: Decimal, cash: Decimal, green: bool) -> None:
        pending_buys = {symbol: decimal_value(pending["payload"]["notional"])
                        for symbol, pending in self.state.pending.items() if "notional" in pending["payload"]}
        reserved = sum(pending_buys.values(), ZERO)
        cash = cash * Decimal("0.999") - reserved  # Leave room for trading fees.
        gross = sum((position.gross for position in positions.values()), ZERO) + reserved
        occupied = len(positions.keys() | pending_buys.keys())
        candidates = [(symbol, metrics[symbol]) for symbol in self.config.symbols
                      if symbol in metrics and symbol not in positions and symbol not in self.state.pending
                      and symbol not in self.state.pending_closes and symbol not in self.state.cooldowns
                      and entry_signal(symbol, metrics[symbol], metrics.get("SPY"))]
        for symbol, metric in sorted(candidates, key=lambda item: (-item[1].rank_score, item[0])):
            if occupied >= MAX_POSITIONS:
                break
            holding_bars = max(1, (session.closes - timedelta(minutes=12) - self.now()) / BAR_INTERVAL)
            intraday_sigma = metric.sigma * math.sqrt(holding_bars)
            amount = position_notional(equity, intraday_sigma, gross, cash, self.config.max_position_frac, green)
            if amount and self.send(session, symbol, "buy", f"{amount:.2f}", "trend entry", entry=True):
                gross += amount
                cash -= amount
                occupied += 1

    def cycle(self) -> None:
        now = self.now()
        session = session_for(now.astimezone(NY).date())
        if session is None or not session.is_open(now):
            self.urgent_unresolved = False
            return
        day = session.opens.date().isoformat()
        self.urgent_unresolved = session.must_flatten(now) or self.state.halted_date == day
        self.reconcile(session)
        if session.must_flatten(self.now()) or self.state.halted_date == day:
            reason = "mandatory session close" if session.must_flatten(self.now()) else "daily loss circuit breaker"
            self.flatten(session, reason)
            return

        positions = stock_positions(self.api("/v1/positions")["items"])
        self.sync_positions(positions, self.now())
        self.save()
        attempted: set[str] = set()
        try:
            account = self.api("/v1/account")
            equity = decimal_value(account["equity"])
        except (REQUEST_ERRORS + (KeyError,)):
            self.exit_positions(session, positions, {}, self.state.green_date == day, attempted)
            self.save()
            raise
        self.state.update_day(day, equity)
        self.save()
        if self.state.halted_date == day:
            LOG.warning("Daily loss circuit breaker tripped for %s", day)
            self.flatten(session, "daily loss circuit breaker")
            return

        green = self.state.green_date == day
        self.exit_positions(session, positions, {}, green, attempted)
        entry_window = session.allows_entry(self.now())
        symbols = set(positions) - attempted
        if entry_window:
            symbols.update(self.config.symbols)
        if symbols:
            metrics = self.read_metrics(symbols | {"SPY"}, session)
            if session.must_flatten(self.now()):
                self.flatten(session, "mandatory session close")
            else:
                self.exit_positions(session, positions, metrics, green, attempted)
                if session.allows_entry(self.now()):
                    # Buying power may include margin. The cash balance is the tighter bound.
                    cash = min(decimal_value(account["cash"]), decimal_value(account["buying_power"]))
                    self.enter_positions(session, positions, metrics, equity, cash, green)
        self.save()

    def run(self) -> int:
        while True:
            try:
                self.cycle()
            except HTTPError as exc:
                LOG.warning("Cycle: %s", describe_http_error(exc, self.config.api_key))
                if self.config.once:
                    return 1
            except (REQUEST_ERRORS + (AttributeError, KeyError, TypeError)) as exc:
                LOG.warning("Cycle failed (%s): %s", type(exc).__name__, exc)
                if self.config.once:
                    return 1
            if self.config.once:
                return 0
            interval = self.config.poll_seconds
            sleep(min(interval, 15) if self.urgent_unresolved else interval)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = Config.from_env()
        guard = nullcontext() if config.dry_run else state_lock(config.state_file)
        with guard:
            state = State.load(config.state_file)
            feed = PriceFeed(os.environ.get("PRICE_FEED_URL", "").strip() or YAHOO_CHART)
            return Bot(config, state, feed).run()
    except KeyboardInterrupt:
        LOG.info("Stopped by operator")
        return 0
    except (OSError, ValueError, TypeError) as exc:
        LOG.error("Startup failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
