"""
kalshi_volume_scanner.py

Production-oriented Kalshi volume scanner with:
  - authenticated REST and WebSocket support
  - real-time trade monitoring
  - whale detection
  - liquidity scoring
  - CSV export
  - JSON snapshots for dashboards
  - optional aiohttp control API for a static dashboard

This module is designed to be self-contained so it can be deployed on a VPS
without depending on the existing Binance-focused project components.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import csv
import json
import logging
import os
import signal
import ssl
import time
import uuid
from collections import Counter, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Deque, Iterable, Optional
from urllib.parse import urlencode

import aiohttp
from aiohttp import web
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding


UTC = timezone.utc
DEFAULT_BASE_URL = "https://demo-api.kalshi.co/trade-api/v2"
DEFAULT_WS_URL = "wss://demo-api.kalshi.co/trade-api/ws/v2"
DEFAULT_MARKET_URL_TEMPLATE = "https://api.elections.kalshi.com/trade-api/v2/events/{event_ticker}"
SCAN_MIN_INTERVAL = 10
SCAN_MAX_INTERVAL = 300


def utc_now() -> datetime:
    """Return the current UTC time."""
    return datetime.now(tz=UTC)


def ensure_directory(path: Path) -> Path:
    """Create *path* if needed and return it."""
    path.mkdir(parents=True, exist_ok=True)
    return path


def configure_logging(log_dir: Path, level: str = "INFO") -> logging.Logger:
    """Configure a logger for the scanner subsystem."""
    ensure_directory(log_dir)
    logger = logging.getLogger("kalshi.scanner")
    if logger.handlers:
        return logger

    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        "%Y-%m-%dT%H:%M:%S",
    )

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    logger.addHandler(console)

    file_handler = logging.FileHandler(log_dir / "scanner.log", encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    logger.propagate = False
    return logger


@dataclass(slots=True)
class Trade:
    """Normalized representation of a Kalshi trade."""

    trade_id: str
    market_ticker: str
    event_ticker: str
    market_title: str
    yes_price_dollars: float
    no_price_dollars: float
    count: float
    taker_side: str
    ts: int
    created_at: str
    dollar_notional: float
    category: str
    liquidity_score: float
    whale_score: float
    is_whale: bool
    market_url: str


@dataclass(slots=True)
class Market:
    """Normalized representation of a Kalshi market."""

    ticker: str
    event_ticker: str
    title: str
    category: str
    status: str
    close_time: str
    volume: float
    open_interest: float
    dollar_volume: float
    yes_bid_dollars: float
    yes_ask_dollars: float
    no_bid_dollars: float
    no_ask_dollars: float
    last_price_dollars: float
    liquidity_score: float
    market_url: str
    last_updated: str


@dataclass(slots=True)
class WhaleAlert:
    """Alert emitted when trade flow crosses whale thresholds."""

    trade_id: str
    market_ticker: str
    event_ticker: str
    title: str
    dollar_notional: float
    whale_score: float
    liquidity_score: float
    signal_bias: float
    taker_side: str
    created_at: str
    market_url: str


@dataclass(slots=True)
class ScannerStatistics:
    """Aggregated scanner counters."""

    trades_seen: int = 0
    whale_trades: int = 0
    reconnects: int = 0
    csv_exports: int = 0
    rest_fallback_cycles: int = 0
    last_trade_at: str = ""
    started_at: str = field(default_factory=lambda: utc_now().isoformat())


class KalshiAPIClient:
    """Async Kalshi REST and WebSocket client with RSA-PSS request signing."""

    def __init__(
        self,
        api_key_id: str,
        private_key_path: str,
        base_url: str = DEFAULT_BASE_URL,
        ws_url: str = DEFAULT_WS_URL,
        request_timeout: int = 20,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        """Initialize the API client."""
        self.api_key_id = api_key_id
        self.private_key_path = private_key_path
        self.base_url = base_url.rstrip("/")
        self.ws_url = ws_url
        self.request_timeout = request_timeout
        self.logger = logger or logging.getLogger("kalshi.scanner.client")
        self._session: aiohttp.ClientSession | None = None
        self._private_key = self._load_private_key(private_key_path)

    @staticmethod
    def _load_private_key(private_key_path: str) -> Any:
        """Load the Kalshi private key from disk."""
        with open(private_key_path, "rb") as handle:
            return serialization.load_pem_private_key(handle.read(), password=None)

    async def __aenter__(self) -> "KalshiAPIClient":
        """Enter async context."""
        await self.open()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        """Exit async context."""
        await self.close()

    async def open(self) -> None:
        """Open the shared HTTP session if needed."""
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.request_timeout)
            connector = aiohttp.TCPConnector(ssl=ssl.create_default_context())
            self._session = aiohttp.ClientSession(timeout=timeout, connector=connector)

    async def close(self) -> None:
        """Close the shared HTTP session."""
        if self._session and not self._session.closed:
            await self._session.close()

    def _signature_headers(self, method: str, path: str) -> dict[str, str]:
        """Build Kalshi authentication headers for the given request."""
        timestamp = str(int(time.time() * 1000))
        unsigned_path = path.split("?")[0]
        message = f"{timestamp}{method.upper()}{unsigned_path}".encode("utf-8")
        signature = self._private_key.sign(
            message,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
        encoded = base64.b64encode(signature).decode("utf-8")
        return {
            "KALSHI-ACCESS-KEY": self.api_key_id,
            "KALSHI-ACCESS-TIMESTAMP": timestamp,
            "KALSHI-ACCESS-SIGNATURE": encoded,
        }

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        auth_required: bool = True,
    ) -> dict[str, Any]:
        """Execute a signed or public REST request."""
        await self.open()
        assert self._session is not None

        query = f"?{urlencode(params, doseq=True)}" if params else ""
        full_path = f"{path}{query}"
        headers: dict[str, str] = {}
        if auth_required:
            headers.update(self._signature_headers(method, full_path))
        if json_body is not None:
            headers["Content-Type"] = "application/json"

        url = f"{self.base_url}{full_path}"
        async with self._session.request(method.upper(), url, headers=headers, json=json_body) as response:
            text = await response.text()
            if response.status >= 400:
                raise RuntimeError(f"Kalshi request failed: {response.status} {text}")
            if not text.strip():
                return {}
            return json.loads(text)

    async def health_check(self) -> dict[str, Any]:
        """Return basic account health information."""
        return await self.request("GET", "/portfolio/balance", auth_required=True)

    async def get_markets(
        self,
        *,
        limit: int = 1000,
        status: str = "open",
        cursor: Optional[str] = None,
        series_ticker: Optional[str] = None,
    ) -> dict[str, Any]:
        """Fetch a page of markets."""
        params: dict[str, Any] = {"limit": min(limit, 1000), "status": status}
        if cursor:
            params["cursor"] = cursor
        if series_ticker:
            params["series_ticker"] = series_ticker
        return await self.request("GET", "/markets", params=params, auth_required=False)

    async def get_all_markets(self, *, status: str = "open") -> list[dict[str, Any]]:
        """Fetch all market pages for the given status."""
        cursor: Optional[str] = None
        markets: list[dict[str, Any]] = []
        while True:
            payload = await self.get_markets(limit=1000, status=status, cursor=cursor)
            markets.extend(payload.get("markets", []))
            cursor = payload.get("cursor")
            if not cursor:
                return markets

    async def get_market(self, ticker: str) -> dict[str, Any]:
        """Fetch a single market."""
        return await self.request("GET", f"/markets/{ticker}", auth_required=False)

    async def get_orderbook(self, ticker: str, depth: int = 10) -> dict[str, Any]:
        """Fetch market orderbook."""
        return await self.request("GET", f"/markets/{ticker}/orderbook", params={"depth": depth}, auth_required=True)

    async def get_positions(self) -> dict[str, Any]:
        """Fetch current positions."""
        return await self.request("GET", "/portfolio/positions", auth_required=True)

    async def get_fills(self, *, limit: int = 100) -> dict[str, Any]:
        """Fetch recent fills."""
        return await self.request("GET", "/portfolio/fills", params={"limit": limit}, auth_required=True)

    async def place_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Submit an order to Kalshi."""
        return await self.request("POST", "/portfolio/orders", json_body=payload, auth_required=True)

    async def connect_websocket(self) -> aiohttp.ClientWebSocketResponse:
        """Open the authenticated Kalshi WebSocket."""
        await self.open()
        assert self._session is not None
        headers = self._signature_headers("GET", "/trade-api/ws/v2")
        return await self._session.ws_connect(self.ws_url, headers=headers, heartbeat=30)


class VolumeScanner:
    """Real-time whale scanner for Kalshi markets."""

    def __init__(
        self,
        client: KalshiAPIClient,
        config: dict[str, Any],
        *,
        output_dir: str = "kalshi_runtime",
        dashboard_path: str = "kalshi_scanner_dashboard.html",
    ) -> None:
        """Initialize the scanner."""
        self.client = client
        self.config = config
        self.output_dir = ensure_directory(Path(output_dir))
        self.log_dir = ensure_directory(self.output_dir / "logs")
        self.export_dir = ensure_directory(self.output_dir / "exports")
        self.snapshot_dir = ensure_directory(self.output_dir / "snapshots")
        self.dashboard_path = Path(dashboard_path)
        self.logger = configure_logging(self.log_dir, config.get("logging", {}).get("level", "INFO"))
        self.logger = logging.getLogger("kalshi.scanner")

        scanner_cfg = config.get("scanner", {})
        self.scan_interval = max(
            SCAN_MIN_INTERVAL,
            min(SCAN_MAX_INTERVAL, int(scanner_cfg.get("scan_interval_seconds", 15))),
        )
        self.volume_threshold = float(scanner_cfg.get("volume_threshold", 1000))
        self.whale_threshold = float(scanner_cfg.get("whale_threshold", 2500))
        self.snapshot_limit = int(scanner_cfg.get("snapshot_trade_limit", 500))
        self.max_markets = int(scanner_cfg.get("max_markets", 2000))
        self.market_url_template = config.get("output", {}).get("market_url_template", DEFAULT_MARKET_URL_TEMPLATE)
        self.relative_whale_percentile = float(scanner_cfg.get("relative_whale_percentile", 99))
        self.min_relative_whale_samples = int(scanner_cfg.get("min_relative_whale_samples", 250))

        self.trade_history: Deque[Trade] = deque(maxlen=max(500, self.snapshot_limit))
        self.whale_alerts: Deque[WhaleAlert] = deque(maxlen=250)
        self.markets: dict[str, Market] = {}
        self.recent_market_volume: dict[str, Deque[float]] = {}
        self.recent_trade_notionals: Deque[float] = deque(maxlen=5000)
        self.volume_by_hour: Counter[str] = Counter()
        self.crypto_volume_by_hour: Counter[str] = Counter()
        self.trade_callbacks: list[Callable[[Trade], Awaitable[None] | None]] = []
        self.stats = ScannerStatistics()

        self._running = False
        self._ws_task: asyncio.Task[None] | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._snapshot_task: asyncio.Task[None] | None = None
        self._api_runner: web.AppRunner | None = None

    def register_trade_callback(self, callback: Callable[[Trade], Awaitable[None] | None]) -> None:
        """Register a callback invoked after each normalized trade."""
        self.trade_callbacks.append(callback)

    def market_url(self, ticker: str, event_ticker: str = "") -> str:
        """Return a clickable market or event URL.

        The public Kalshi website routing is not stable enough to derive safely from
        the market ticker alone. We prefer the public event API URL when an
        ``event_ticker`` is available because it is stable and directly inspectable.
        """
        if "{event_ticker}" in self.market_url_template and event_ticker:
            return self.market_url_template.format(ticker=ticker, event_ticker=event_ticker)
        if "{ticker}" in self.market_url_template:
            return self.market_url_template.format(ticker=ticker, event_ticker=event_ticker)
        if event_ticker:
            return f"https://api.elections.kalshi.com/trade-api/v2/events/{event_ticker}"
        return f"https://api.elections.kalshi.com/trade-api/v2/markets/{ticker}"

    def classify_category(self, market_title: str, ticker: str) -> str:
        """Infer a broad category from title and ticker."""
        haystack = f"{market_title} {ticker}".lower()
        category_rules = self.config.get("market_filters", {}).get("categories", {})
        for name, rules in category_rules.items():
            keywords = [str(item).lower() for item in rules.get("keywords", [])]
            if any(keyword in haystack for keyword in keywords):
                return name
        return "other"

    def compute_liquidity_score(self, raw_market: dict[str, Any]) -> float:
        """Estimate a 0-100 liquidity score from price, spread, and activity."""
        yes_bid = float(raw_market.get("yes_bid_dollars") or raw_market.get("yes_bid", 0) or 0)
        yes_ask = float(raw_market.get("yes_ask_dollars") or raw_market.get("yes_ask", 1) or 1)
        volume = float(raw_market.get("volume") or raw_market.get("volume_fp") or 0)
        open_interest = float(raw_market.get("open_interest") or raw_market.get("open_interest_fp") or 0)
        dollar_volume = float(raw_market.get("dollar_volume") or 0)

        spread = max(0.0, yes_ask - yes_bid)
        spread_score = max(0.0, 40.0 - (spread * 100))
        volume_score = min(35.0, dollar_volume / 5000.0 * 35.0)
        interest_score = min(25.0, open_interest / 2000.0 * 25.0)
        return round(min(100.0, spread_score + volume_score + interest_score + min(10.0, volume / 500.0)), 2)

    def normalize_market(self, raw_market: dict[str, Any]) -> Market:
        """Convert raw market JSON into a normalized Market dataclass."""
        ticker = raw_market.get("ticker", "")
        title = raw_market.get("title", raw_market.get("subtitle", ticker))
        category = self.classify_category(title, ticker)
        return Market(
            ticker=ticker,
            event_ticker=str(raw_market.get("event_ticker", "")),
            title=title,
            category=category,
            status=str(raw_market.get("status", "")),
            close_time=str(raw_market.get("close_time", raw_market.get("close_date", ""))),
            volume=float(raw_market.get("volume") or raw_market.get("volume_fp") or 0),
            open_interest=float(raw_market.get("open_interest") or raw_market.get("open_interest_fp") or 0),
            dollar_volume=float(raw_market.get("dollar_volume") or 0),
            yes_bid_dollars=float(raw_market.get("yes_bid_dollars") or raw_market.get("yes_bid") or 0),
            yes_ask_dollars=float(raw_market.get("yes_ask_dollars") or raw_market.get("yes_ask") or 0),
            no_bid_dollars=float(raw_market.get("no_bid_dollars") or raw_market.get("no_bid") or 0),
            no_ask_dollars=float(raw_market.get("no_ask_dollars") or raw_market.get("no_ask") or 0),
            last_price_dollars=float(raw_market.get("last_price_dollars") or raw_market.get("price_dollars") or 0),
            liquidity_score=self.compute_liquidity_score(raw_market),
            market_url=self.market_url(ticker, str(raw_market.get("event_ticker", ""))),
            last_updated=utc_now().isoformat(),
        )

    def _percentile(self, values: Iterable[float], percentile: float) -> float:
        """Return a simple percentile without third-party dependencies."""
        data = sorted(float(value) for value in values)
        if not data:
            return 0.0
        if len(data) == 1:
            return data[0]
        rank = max(0.0, min(100.0, percentile)) / 100.0 * (len(data) - 1)
        lower = int(rank)
        upper = min(lower + 1, len(data) - 1)
        weight = rank - lower
        return data[lower] * (1 - weight) + data[upper] * weight

    def current_whale_cutoff(self) -> float:
        """Return the active whale cutoff.

        We keep the configured absolute threshold, but if the live tape is much
        smaller than that we also support a relative threshold based on the recent
        notional distribution. This makes the dashboard useful on quieter feeds.
        """
        absolute = self.whale_threshold
        if len(self.recent_trade_notionals) < self.min_relative_whale_samples:
            return absolute
        relative = self._percentile(self.recent_trade_notionals, self.relative_whale_percentile)
        return round(min(absolute, max(self.volume_threshold, relative)), 4)

    async def refresh_markets(self) -> None:
        """Refresh the open market cache from REST."""
        markets = await self.client.get_all_markets(status=self.config.get("scanner", {}).get("market_status", "open"))
        count = 0
        for raw in markets[: self.max_markets]:
            market = self.normalize_market(raw)
            self.markets[market.ticker] = market
            count += 1
        self.logger.info("Refreshed %s markets", count)
        await self.write_snapshot()

    def _recent_flow_bias(self, market_ticker: str) -> float:
        """Return a -1 to 1 directional bias from recent trade history."""
        relevant = [trade for trade in list(self.trade_history)[-30:] if trade.market_ticker == market_ticker]
        if not relevant:
            return 0.0
        score = 0.0
        for trade in relevant:
            direction = 1.0 if trade.taker_side.lower() == "yes" else -1.0
            score += direction * min(2.0, trade.dollar_notional / max(self.volume_threshold, 1.0))
        return max(-1.0, min(1.0, score / max(len(relevant), 1)))

    def normalize_trade(self, raw_trade: dict[str, Any]) -> Trade:
        """Convert a trade update into a normalized Trade dataclass."""
        market_ticker = str(raw_trade.get("market_ticker", ""))
        market = self.markets.get(market_ticker)
        title = market.title if market else market_ticker
        event_ticker = market.event_ticker if market else str(raw_trade.get("event_ticker", ""))
        yes_price = float(raw_trade.get("yes_price_dollars") or raw_trade.get("yes_price") or 0)
        no_price = float(raw_trade.get("no_price_dollars") or raw_trade.get("no_price") or max(0.0, 1.0 - yes_price))
        count = float(raw_trade.get("count_fp") or raw_trade.get("count") or 0)
        dollar_notional = round(yes_price * count, 4)
        liquidity_score = market.liquidity_score if market else 0.0
        whale_score = round((dollar_notional / max(self.whale_threshold, 1.0)) * 50 + liquidity_score * 0.5, 2)
        return Trade(
            trade_id=str(raw_trade.get("trade_id", str(uuid.uuid4()))),
            market_ticker=market_ticker,
            event_ticker=event_ticker,
            market_title=title,
            yes_price_dollars=yes_price,
            no_price_dollars=no_price,
            count=count,
            taker_side=str(raw_trade.get("taker_side", "unknown")),
            ts=int(raw_trade.get("ts") or time.time()),
            created_at=utc_now().isoformat(),
            dollar_notional=dollar_notional,
            category=market.category if market else self.classify_category(title, market_ticker),
            liquidity_score=liquidity_score,
            whale_score=whale_score,
            is_whale=dollar_notional >= self.whale_threshold,
            market_url=self.market_url(market_ticker, event_ticker),
        )

    async def handle_trade(self, trade: Trade) -> None:
        """Process a normalized trade."""
        self.trade_history.appendleft(trade)
        self.recent_trade_notionals.appendleft(trade.dollar_notional)
        self.stats.trades_seen += 1
        self.stats.last_trade_at = trade.created_at
        hour_bucket = datetime.fromtimestamp(trade.ts, tz=UTC).strftime("%Y-%m-%d %H:00")
        self.volume_by_hour[hour_bucket] += trade.dollar_notional
        if trade.category == "crypto":
            self.crypto_volume_by_hour[hour_bucket] += trade.dollar_notional
        self.recent_market_volume.setdefault(trade.market_ticker, deque(maxlen=32)).appendleft(trade.dollar_notional)

        if trade.market_ticker in self.markets:
            market = self.markets[trade.market_ticker]
            market.dollar_volume = round(market.dollar_volume + trade.dollar_notional, 4)
            market.last_price_dollars = trade.yes_price_dollars
            market.last_updated = utc_now().isoformat()

        active_whale_cutoff = self.current_whale_cutoff()
        trade.is_whale = trade.dollar_notional >= active_whale_cutoff
        trade.whale_score = round((trade.dollar_notional / max(active_whale_cutoff, 1.0)) * 50 + trade.liquidity_score * 0.5, 2)

        if trade.dollar_notional >= self.volume_threshold:
            self.logger.info(
                "Trade %s | %s | %s contracts | $%.2f | whale=%s | cutoff=$%.2f",
                trade.market_ticker,
                trade.taker_side,
                trade.count,
                trade.dollar_notional,
                trade.is_whale,
                active_whale_cutoff,
            )

        if trade.is_whale:
            self.stats.whale_trades += 1
            alert = WhaleAlert(
                trade_id=trade.trade_id,
                market_ticker=trade.market_ticker,
                event_ticker=trade.event_ticker,
                title=trade.market_title,
                dollar_notional=trade.dollar_notional,
                whale_score=trade.whale_score,
                liquidity_score=trade.liquidity_score,
                signal_bias=self._recent_flow_bias(trade.market_ticker),
                taker_side=trade.taker_side,
                created_at=trade.created_at,
                market_url=trade.market_url,
            )
            self.whale_alerts.appendleft(alert)
            self._append_jsonl(self.log_dir / "whales.jsonl", asdict(alert))

        self._append_jsonl(self.log_dir / "trades.jsonl", asdict(trade))
        for callback in self.trade_callbacks:
            result = callback(trade)
            if asyncio.iscoroutine(result):
                await result

    async def scan_once(self) -> None:
        """REST fallback cycle using recent fills and market refresh."""
        self.stats.rest_fallback_cycles += 1
        await self.refresh_markets()
        await self.write_snapshot()

    async def _websocket_loop(self) -> None:
        """Maintain a live trade/ticker WebSocket subscription."""
        while self._running:
            try:
                ws = await self.client.connect_websocket()
                self.logger.info("Connected to Kalshi WebSocket")
                await ws.send_json({"id": 1, "cmd": "subscribe", "params": {"channels": ["trade", "ticker"]}})
                async for message in ws:
                    if not self._running:
                        break
                    if message.type != aiohttp.WSMsgType.TEXT:
                        continue
                    payload = json.loads(message.data)
                    event_type = payload.get("type")
                    msg = payload.get("msg", {})
                    if event_type == "trade":
                        await self.handle_trade(self.normalize_trade(msg))
                    elif event_type == "ticker":
                        await self.handle_ticker(msg)
                await ws.close()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.stats.reconnects += 1
                self.logger.warning("WebSocket error: %s", exc)
                await asyncio.sleep(3)

    async def handle_ticker(self, ticker_msg: dict[str, Any]) -> None:
        """Update market state from a ticker message."""
        market_ticker = str(ticker_msg.get("market_ticker", ""))
        existing = self.markets.get(market_ticker)
        if existing is None:
            raw_market = {
                "ticker": market_ticker,
                "title": market_ticker,
                "volume_fp": ticker_msg.get("volume_fp"),
                "open_interest_fp": ticker_msg.get("open_interest_fp"),
                "dollar_volume": ticker_msg.get("dollar_volume"),
                "yes_bid_dollars": ticker_msg.get("yes_bid_dollars"),
                "yes_ask_dollars": ticker_msg.get("yes_ask_dollars"),
                "price_dollars": ticker_msg.get("price_dollars"),
                "status": "open",
            }
            self.markets[market_ticker] = self.normalize_market(raw_market)
            return

        existing.yes_bid_dollars = float(ticker_msg.get("yes_bid_dollars") or existing.yes_bid_dollars)
        existing.yes_ask_dollars = float(ticker_msg.get("yes_ask_dollars") or existing.yes_ask_dollars)
        existing.last_price_dollars = float(ticker_msg.get("price_dollars") or existing.last_price_dollars)
        existing.volume = float(ticker_msg.get("volume_fp") or existing.volume)
        existing.open_interest = float(ticker_msg.get("open_interest_fp") or existing.open_interest)
        existing.dollar_volume = float(ticker_msg.get("dollar_volume") or existing.dollar_volume)
        existing.liquidity_score = self.compute_liquidity_score(asdict(existing))
        existing.last_updated = utc_now().isoformat()

    async def _periodic_market_refresh(self) -> None:
        """Refresh markets metadata on a schedule."""
        while self._running:
            try:
                await self.refresh_markets()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.warning("Market refresh failed: %s", exc)
            await asyncio.sleep(max(self.scan_interval, 30))

    async def _periodic_snapshots(self) -> None:
        """Persist JSON snapshots on a schedule."""
        while self._running:
            try:
                await self.write_snapshot()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.warning("Snapshot write failed: %s", exc)
            await asyncio.sleep(self.scan_interval)

    def top_markets(self, limit: int = 20) -> list[Market]:
        """Return markets ranked by recent whale activity and liquidity."""
        whale_counts = Counter(alert.market_ticker for alert in self.whale_alerts)
        ranked = sorted(
            self.markets.values(),
            key=lambda market: (
                whale_counts.get(market.ticker, 0),
                market.dollar_volume,
                market.liquidity_score,
            ),
            reverse=True,
        )
        return ranked[:limit]

    async def export_to_csv(self, filename: Optional[str] = None) -> Path:
        """Export tracked trades to CSV."""
        ensure_directory(self.export_dir)
        output = self.export_dir / (filename or f"kalshi_trades_{utc_now().strftime('%Y%m%d_%H%M%S')}.csv")
        rows = [asdict(trade) for trade in self.trade_history]
        fieldnames = list(rows[0].keys()) if rows else list(Trade.__dataclass_fields__.keys())
        with open(output, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        self.stats.csv_exports += 1
        self.logger.info("Exported %s trades to %s", len(rows), output)
        return output

    async def write_snapshot(self) -> None:
        """Write a dashboard-friendly JSON snapshot."""
        snapshot = {
            "generated_at": utc_now().isoformat(),
            "scanner": {
                "scan_interval": self.scan_interval,
                "volume_threshold": self.volume_threshold,
                "whale_threshold": self.whale_threshold,
                "running": self._running,
            },
            "stats": asdict(self.stats),
            "latest_trades": [asdict(trade) for trade in list(self.trade_history)[:20]],
            "whale_alerts": [asdict(alert) for alert in list(self.whale_alerts)[:20]],
            "top_markets": [asdict(market) for market in self.top_markets(20)],
            "volume_by_hour": [{"hour": hour, "dollar_volume": value} for hour, value in sorted(self.volume_by_hour.items())],
        }
        with open(self.snapshot_dir / "scanner_state.json", "w", encoding="utf-8") as handle:
            json.dump(snapshot, handle, indent=2)

    def _append_jsonl(self, path: Path, record: dict[str, Any]) -> None:
        """Append a record to a JSONL file."""
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, default=str) + "\n")

    async def start(self) -> None:
        """Start the live scanner tasks."""
        if self._running:
            return
        self._running = True
        await self.refresh_markets()
        self._ws_task = asyncio.create_task(self._websocket_loop(), name="kalshi-ws-loop")
        self._refresh_task = asyncio.create_task(self._periodic_market_refresh(), name="kalshi-refresh")
        self._snapshot_task = asyncio.create_task(self._periodic_snapshots(), name="kalshi-snapshots")
        self.logger.info("Volume scanner started")

    async def stop(self) -> None:
        """Stop the live scanner tasks."""
        self._running = False
        for task in (self._ws_task, self._refresh_task, self._snapshot_task):
            if task:
                task.cancel()
        await asyncio.gather(
            *(task for task in (self._ws_task, self._refresh_task, self._snapshot_task) if task),
            return_exceptions=True,
        )
        self._ws_task = None
        self._refresh_task = None
        self._snapshot_task = None
        await self.write_snapshot()
        self.logger.info("Volume scanner stopped")

    def api_app(self, bot: Any | None = None) -> web.Application:
        """Build an aiohttp API for the static dashboard."""
        app = web.Application()
        app["scanner"] = self
        app["bot"] = bot
        app.router.add_get("/", self._serve_dashboard)
        app.router.add_get("/api/state", self._api_state)
        app.router.add_get("/api/trades", self._api_trades)
        app.router.add_get("/api/markets", self._api_markets)
        app.router.add_get("/api/volume", self._api_volume)
        app.router.add_get("/api/export/csv", self._api_export_csv)
        app.router.add_post("/api/control/start", self._api_start)
        app.router.add_post("/api/control/stop", self._api_stop)
        app.router.add_post("/api/control/config", self._api_update_config)
        return app

    async def serve_api(self, host: str = "0.0.0.0", port: int = 8010, bot: Any | None = None) -> None:
        """Start the optional dashboard/API server."""
        if self._api_runner is not None:
            return
        app = self.api_app(bot=bot)
        self._api_runner = web.AppRunner(app)
        await self._api_runner.setup()
        site = web.TCPSite(self._api_runner, host=host, port=port)
        await site.start()
        self.logger.info("Dashboard API available at http://%s:%s", host, port)

    async def stop_api(self) -> None:
        """Stop the optional dashboard/API server."""
        if self._api_runner:
            await self._api_runner.cleanup()
            self._api_runner = None

    async def _serve_dashboard(self, request: web.Request) -> web.Response:
        """Serve the static dashboard HTML."""
        if not self.dashboard_path.exists():
            return web.Response(text="Dashboard file not found", status=404)
        return web.Response(text=self.dashboard_path.read_text(encoding="utf-8"), content_type="text/html")

    async def _api_state(self, request: web.Request) -> web.Response:
        """Return scanner and optional bot status."""
        bot = request.app["bot"]
        payload: dict[str, Any] = {
            "scanner": {
                "stats": asdict(self.stats),
                "config": {
                    "scan_interval": self.scan_interval,
                    "volume_threshold": self.volume_threshold,
                    "whale_threshold": self.whale_threshold,
                },
                "latest_trades": [asdict(trade) for trade in list(self.trade_history)[:20]],
                "whale_alerts": [asdict(alert) for alert in list(self.whale_alerts)[:20]],
                "top_markets": [asdict(market) for market in self.top_markets(15)],
                "volume_by_hour": [{"hour": hour, "dollar_volume": value} for hour, value in sorted(self.volume_by_hour.items())],
                "crypto_volume_by_hour": [
                    {"hour": hour, "dollar_volume": value}
                    for hour, value in sorted(self.crypto_volume_by_hour.items())
                ],
            }
        }
        if bot is not None and hasattr(bot, "dashboard_summary"):
            payload["bot"] = bot.dashboard_summary()
        return web.json_response(payload)

    async def _api_trades(self, request: web.Request) -> web.Response:
        """Return recent trades."""
        limit = int(request.query.get("limit", "20"))
        return web.json_response([asdict(trade) for trade in list(self.trade_history)[:limit]])

    async def _api_markets(self, request: web.Request) -> web.Response:
        """Return ranked market snapshots."""
        limit = int(request.query.get("limit", "20"))
        return web.json_response([asdict(market) for market in self.top_markets(limit)])

    async def _api_volume(self, request: web.Request) -> web.Response:
        """Return volume by hour."""
        return web.json_response([{"hour": hour, "dollar_volume": value} for hour, value in sorted(self.volume_by_hour.items())])

    async def _api_export_csv(self, request: web.Request) -> web.Response:
        """Trigger and return the path for a CSV export."""
        output = await self.export_to_csv()
        return web.json_response({"path": str(output)})

    async def _api_start(self, request: web.Request) -> web.Response:
        """Start scanner tasks."""
        await self.start()
        return web.json_response({"status": "started"})

    async def _api_stop(self, request: web.Request) -> web.Response:
        """Stop scanner tasks."""
        await self.stop()
        return web.json_response({"status": "stopped"})

    async def _api_update_config(self, request: web.Request) -> web.Response:
        """Apply runtime scanner overrides from the dashboard."""
        payload = await request.json()
        if "scan_interval" in payload:
            self.scan_interval = max(SCAN_MIN_INTERVAL, min(SCAN_MAX_INTERVAL, int(payload["scan_interval"])))
        if "volume_threshold" in payload:
            self.volume_threshold = max(1.0, float(payload["volume_threshold"]))
        if "whale_threshold" in payload:
            self.whale_threshold = max(self.volume_threshold, float(payload["whale_threshold"]))
        return web.json_response(
            {
                "status": "updated",
                "scan_interval": self.scan_interval,
                "volume_threshold": self.volume_threshold,
                "whale_threshold": self.whale_threshold,
            }
        )


def load_config(config_path: str) -> dict[str, Any]:
    """Load JSON config from disk."""
    with open(config_path, "r", encoding="utf-8") as handle:
        return json.load(handle)


async def run_scanner(args: argparse.Namespace) -> None:
    """CLI entrypoint for scanner execution."""
    config = load_config(args.config)
    api_cfg = config.get("api", {})
    api_key_id = os.getenv("KALSHI_API_KEY_ID", api_cfg.get("api_key_id", ""))
    private_key_path = os.getenv("KALSHI_PRIVATE_KEY_PATH", api_cfg.get("private_key_path", ""))
    base_url = os.getenv("KALSHI_BASE_URL", api_cfg.get("base_url", DEFAULT_BASE_URL))
    ws_url = os.getenv("KALSHI_WS_URL", api_cfg.get("ws_url", DEFAULT_WS_URL))

    if not api_key_id or not private_key_path:
        raise SystemExit("KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PATH must be configured.")

    async with KalshiAPIClient(
        api_key_id=api_key_id,
        private_key_path=private_key_path,
        base_url=base_url,
        ws_url=ws_url,
    ) as client:
        scanner = VolumeScanner(client, config, output_dir=args.output_dir, dashboard_path=args.dashboard)
        if args.serve_api:
            await scanner.serve_api(host=args.host, port=args.port)

        await scanner.start()

        stop_event = asyncio.Event()

        def _request_shutdown() -> None:
            stop_event.set()

        loop = asyncio.get_running_loop()
        for signame in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(signame, _request_shutdown)
            except NotImplementedError:
                pass

        if args.once:
            await asyncio.sleep(args.once_sleep)
            stop_event.set()

        await stop_event.wait()
        await scanner.stop()
        await scanner.stop_api()


def build_parser() -> argparse.ArgumentParser:
    """Create the scanner CLI parser."""
    parser = argparse.ArgumentParser(description="Kalshi volume scanner")
    parser.add_argument("--config", default="config.json", help="Path to the JSON config")
    parser.add_argument("--output-dir", default="kalshi_runtime", help="Runtime directory for logs and snapshots")
    parser.add_argument("--dashboard", default="kalshi_scanner_dashboard.html", help="Path to dashboard HTML")
    parser.add_argument("--serve-api", action="store_true", help="Serve the dashboard/API alongside the scanner")
    parser.add_argument("--host", default="0.0.0.0", help="Dashboard host")
    parser.add_argument("--port", default=8010, type=int, help="Dashboard port")
    parser.add_argument("--once", action="store_true", help="Run briefly, useful for smoke tests")
    parser.add_argument("--once-sleep", default=20, type=int, help="Seconds to stay alive in --once mode")
    return parser


def main() -> None:
    """Example CLI usage for VPS deployment."""
    parser = build_parser()
    args = parser.parse_args()
    asyncio.run(run_scanner(args))


if __name__ == "__main__":
    main()
