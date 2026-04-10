"""
whale_following_bot.py

Automated Kalshi whale-following bot with:
  - signal generation
  - optional live order execution
  - paper trading mode
  - stop loss / take profit management
  - P&L tracking
  - performance reports
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import math
import os
import signal
import uuid
from collections import Counter, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Deque, Optional

from crypto_agent import CryptoTradeAgent
from kalshi_volume_scanner import (
    DEFAULT_BASE_URL,
    DEFAULT_WS_URL,
    KalshiAPIClient,
    Trade,
    VolumeScanner,
    ensure_directory,
    load_config,
)


UTC = timezone.utc


def utc_now() -> datetime:
    """Return current UTC time."""
    return datetime.now(tz=UTC)


@dataclass(slots=True)
class TradingSignal:
    """Signal emitted by the whale-following strategy."""

    market_ticker: str
    market_title: str
    rating: str
    confidence: float
    directional_score: float
    liquidity_score: float
    whale_intensity: float
    recommended_side: str
    notes: list[str]
    size_multiplier: float = 1.0
    llm_action: str = ""
    llm_reason: str = ""
    llm_confidence: float = 0.0
    created_at: str = field(default_factory=lambda: utc_now().isoformat())


@dataclass(slots=True)
class Position:
    """Tracked position state."""

    position_id: str
    market_ticker: str
    side: str
    quantity: int
    entry_price: float
    stop_loss: float
    take_profit: float
    signal_rating: str
    opened_at: str
    status: str = "OPEN"
    exit_price: float = 0.0
    exit_reason: str = ""
    closed_at: str = ""
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0
    fees_paid: float = 0.0


@dataclass(slots=True)
class ExecutionRecord:
    """Persisted execution event."""

    execution_id: str
    event_type: str
    market_ticker: str
    side: str
    quantity: int
    price: float
    signal_rating: str
    pnl: float
    metadata: dict[str, Any]
    created_at: str = field(default_factory=lambda: utc_now().isoformat())


@dataclass(slots=True)
class PerformanceSnapshot:
    """Aggregate performance counters."""

    gross_pnl: float = 0.0
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0
    wins: int = 0
    losses: int = 0
    neutral_exits: int = 0
    trades_opened: int = 0
    trades_closed: int = 0
    max_drawdown: float = 0.0
    peak_equity: float = 0.0
    current_equity: float = 0.0
    started_at: str = field(default_factory=lambda: utc_now().isoformat())


class WhaleFollowingBot:
    """Follow large Kalshi trades and optionally execute positions."""

    def __init__(
        self,
        client: KalshiAPIClient,
        scanner: VolumeScanner,
        config: dict[str, Any],
        *,
        output_dir: str = "kalshi_runtime",
    ) -> None:
        """Initialize the bot and bind it to the scanner."""
        self.client = client
        self.scanner = scanner
        self.config = config
        self.output_dir = ensure_directory(Path(output_dir))
        self.report_dir = ensure_directory(self.output_dir / "reports")
        self.log_dir = ensure_directory(self.output_dir / "logs")
        self.logger = logging.getLogger("kalshi.scanner.bot")
        if not self.logger.handlers:
            handler = logging.FileHandler(self.log_dir / "bot.log", encoding="utf-8")
            formatter = logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
            handler.setFormatter(formatter)
            self.logger.addHandler(handler)
            self.logger.addHandler(logging.StreamHandler())
            self.logger.setLevel(logging.INFO)
            self.logger.propagate = False

        bot_cfg = config.get("bot", {})
        self.profile_name = bot_cfg.get("active_profile", "whale_follower")
        self.profile = bot_cfg.get("profiles", {}).get(self.profile_name, {})
        self.paper_trading = bool(self.profile.get("paper_trading", True))
        self.auto_execute = bool(self.profile.get("auto_execute", True))
        self.max_open_positions = int(self.profile.get("max_open_positions", 5))
        self.max_position_dollars = float(self.profile.get("max_position_dollars", 250))
        self.stop_loss_pct = float(self.profile.get("stop_loss_pct", 0.08))
        self.take_profit_pct = float(self.profile.get("take_profit_pct", 0.15))
        self.min_confidence = float(self.profile.get("min_confidence", 0.58))
        self.refresh_seconds = int(self.profile.get("position_refresh_seconds", 15))
        self.allowed_categories = set(self.profile.get("categories", ["politics", "crypto", "commodities", "sports", "weather"]))

        self.signal_history: Deque[TradingSignal] = deque(maxlen=500)
        self.execution_history: Deque[ExecutionRecord] = deque(maxlen=1000)
        self.positions: dict[str, Position] = {}
        self.market_signal_memory: dict[str, Deque[Trade]] = {}
        self.performance = PerformanceSnapshot()
        self.crypto_agent = CryptoTradeAgent(config, output_dir=output_dir)
        self._risk_loop_task: asyncio.Task[None] | None = None
        self._running = False

        self.scanner.register_trade_callback(self.on_trade)

    async def on_trade(self, trade: Trade) -> None:
        """Consume each trade emitted by the scanner."""
        if trade.category not in self.allowed_categories and "all" not in self.allowed_categories:
            return

        history = self.market_signal_memory.setdefault(trade.market_ticker, deque(maxlen=24))
        history.appendleft(trade)
        signal = self.generate_signal(trade.market_ticker)
        if signal is None:
            return

        market = self.scanner.markets.get(trade.market_ticker)
        agent_decision = await self.crypto_agent.evaluate(trade, signal, market)
        signal.llm_action = agent_decision.action
        signal.llm_reason = agent_decision.reason
        signal.llm_confidence = agent_decision.confidence
        self.signal_history.appendleft(signal)
        self._append_jsonl(self.log_dir / "signals.jsonl", asdict(signal))

        if agent_decision.action == "SKIP":
            self.logger.info("Crypto agent skipped %s: %s", trade.market_ticker, agent_decision.reason)
            return
        if agent_decision.action == "WAIT":
            self.logger.info("Crypto agent deferred %s: %s", trade.market_ticker, agent_decision.reason)
            return
        if agent_decision.action == "REDUCE_SIZE":
            signal.size_multiplier = max(0.1, min(1.0, agent_decision.size_multiplier or 0.5))
        elif agent_decision.action == "EXECUTE":
            signal.size_multiplier = max(0.1, agent_decision.size_multiplier or 1.0)

        if not self.auto_execute:
            return
        if signal.confidence < self.min_confidence:
            return
        if signal.rating not in {"STRONG_BUY", "BUY", "SELL", "STRONG_SELL"}:
            return

        await self.maybe_execute_signal(signal)

    def generate_signal(self, market_ticker: str) -> Optional[TradingSignal]:
        """Generate a 5-level signal from recent whale flow."""
        trades = list(self.market_signal_memory.get(market_ticker, []))
        if len(trades) < 3:
            return None

        latest = trades[0]
        yes_flow = sum(trade.dollar_notional for trade in trades if trade.taker_side.lower() == "yes")
        no_flow = sum(trade.dollar_notional for trade in trades if trade.taker_side.lower() != "yes")
        total_flow = yes_flow + no_flow
        if total_flow <= 0:
            return None

        imbalance = (yes_flow - no_flow) / total_flow
        whale_trades = sum(1 for trade in trades if trade.is_whale)
        whale_intensity = min(1.0, whale_trades / max(4, len(trades)))
        recency_boost = min(1.0, sum(trade.whale_score for trade in trades[:5]) / 300.0)
        liquidity_score = latest.liquidity_score / 100.0
        directional_score = max(-1.0, min(1.0, imbalance * 0.55 + whale_intensity * 0.20 + recency_boost * 0.15 + (liquidity_score - 0.5) * 0.10))
        confidence = min(0.99, abs(directional_score) * 0.55 + whale_intensity * 0.20 + liquidity_score * 0.15 + min(0.10, total_flow / 20000.0))

        notes = [
            f"yes_flow=${yes_flow:,.2f}",
            f"no_flow=${no_flow:,.2f}",
            f"whale_trades={whale_trades}",
            f"liquidity={latest.liquidity_score:.2f}",
        ]

        if directional_score >= 0.65:
            rating = "STRONG_BUY"
            side = "yes"
        elif directional_score >= 0.20:
            rating = "BUY"
            side = "yes"
        elif directional_score <= -0.65:
            rating = "STRONG_SELL"
            side = "no"
        elif directional_score <= -0.20:
            rating = "SELL"
            side = "no"
        else:
            rating = "NEUTRAL"
            side = "flat"

        return TradingSignal(
            market_ticker=market_ticker,
            market_title=latest.market_title,
            rating=rating,
            confidence=round(confidence, 4),
            directional_score=round(directional_score, 4),
            liquidity_score=round(latest.liquidity_score, 2),
            whale_intensity=round(whale_intensity, 4),
            recommended_side=side,
            notes=notes,
        )

    def calculate_position_size(self, signal: TradingSignal, reference_price: float) -> int:
        """Convert profile settings into a contract size."""
        base_dollars = float(self.profile.get("base_position_dollars", 100))
        size_multiplier = {
            "STRONG_BUY": 1.6,
            "BUY": 1.0,
            "NEUTRAL": 0.0,
            "SELL": 1.0,
            "STRONG_SELL": 1.6,
        }.get(signal.rating, 0.0)
        confidence_boost = 0.6 + signal.confidence
        target_dollars = min(
            self.max_position_dollars,
            base_dollars * size_multiplier * confidence_boost * max(0.1, signal.size_multiplier),
        )
        if reference_price <= 0:
            return 0
        quantity = int(max(0, math.floor(target_dollars / reference_price)))
        return max(0, quantity)

    async def maybe_execute_signal(self, signal: TradingSignal) -> None:
        """Open or adjust a position from a signal."""
        if len([position for position in self.positions.values() if position.status == "OPEN"]) >= self.max_open_positions:
            self.logger.info("Position cap reached, skipping %s", signal.market_ticker)
            return
        if any(position.market_ticker == signal.market_ticker and position.status == "OPEN" for position in self.positions.values()):
            return

        market = self.scanner.markets.get(signal.market_ticker)
        reference_price = market.last_price_dollars if market else 0.5
        quantity = self.calculate_position_size(signal, max(reference_price, 0.01))
        if quantity <= 0:
            return

        entry_price = reference_price
        if signal.recommended_side == "yes":
            stop_loss = max(0.01, entry_price * (1 - self.stop_loss_pct))
            take_profit = min(0.99, entry_price * (1 + self.take_profit_pct))
        else:
            stop_loss = min(0.99, entry_price * (1 + self.stop_loss_pct))
            take_profit = max(0.01, entry_price * (1 - self.take_profit_pct))

        position = Position(
            position_id=str(uuid.uuid4()),
            market_ticker=signal.market_ticker,
            side=signal.recommended_side,
            quantity=quantity,
            entry_price=entry_price,
            stop_loss=round(stop_loss, 4),
            take_profit=round(take_profit, 4),
            signal_rating=signal.rating,
            opened_at=utc_now().isoformat(),
        )

        if self.paper_trading:
            self.positions[position.position_id] = position
            self.performance.trades_opened += 1
            self.execution_history.appendleft(
                ExecutionRecord(
                    execution_id=str(uuid.uuid4()),
                    event_type="PAPER_OPEN",
                    market_ticker=position.market_ticker,
                    side=position.side,
                    quantity=position.quantity,
                    price=position.entry_price,
                    signal_rating=position.signal_rating,
                    pnl=0.0,
                    metadata={"mode": "paper"},
                )
            )
            self.logger.info("Opened paper position %s %s x%s", position.market_ticker, position.side, position.quantity)
            return

        order_payload = self.build_order_payload(position)
        response = await self.client.place_order(order_payload)
        self.positions[position.position_id] = position
        self.performance.trades_opened += 1
        self.execution_history.appendleft(
            ExecutionRecord(
                execution_id=str(uuid.uuid4()),
                event_type="LIVE_OPEN",
                market_ticker=position.market_ticker,
                side=position.side,
                quantity=position.quantity,
                price=position.entry_price,
                signal_rating=position.signal_rating,
                pnl=0.0,
                metadata={"response": response},
            )
        )
        self.logger.info("Submitted live order for %s", position.market_ticker)

    def build_order_payload(self, position: Position) -> dict[str, Any]:
        """Build a conservative Kalshi order payload."""
        price_cents = int(round(position.entry_price * 100))
        side = "yes" if position.side == "yes" else "no"
        payload: dict[str, Any] = {
            "ticker": position.market_ticker,
            "client_order_id": position.position_id,
            "action": "buy",
            "side": side,
            "count": position.quantity,
            "count_fp": f"{position.quantity:.2f}",
            "expiration_ts": int((utc_now().timestamp() + 120) * 1000),
            "time_in_force": "good_till_canceled",
            "self_trade_prevention_type": "taker_at_cross",
        }
        if side == "yes":
            payload["yes_price"] = price_cents
            payload["yes_price_dollars"] = f"{position.entry_price:.4f}"
        else:
            payload["no_price"] = price_cents
            payload["no_price_dollars"] = f"{position.entry_price:.4f}"
        return payload

    async def start(self) -> None:
        """Start background risk management."""
        if self._running:
            return
        self._running = True
        self._risk_loop_task = asyncio.create_task(self._risk_loop(), name="kalshi-bot-risk-loop")
        self.logger.info("Whale following bot started")

    async def stop(self) -> None:
        """Stop background risk management and write final report."""
        self._running = False
        if self._risk_loop_task:
            self._risk_loop_task.cancel()
            await asyncio.gather(self._risk_loop_task, return_exceptions=True)
            self._risk_loop_task = None
        await self.write_report()
        self.logger.info("Whale following bot stopped")

    async def _risk_loop(self) -> None:
        """Refresh P&L and manage exits."""
        while self._running:
            try:
                await self.refresh_positions()
                await self.write_report()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.warning("Risk loop error: %s", exc)
            await asyncio.sleep(self.refresh_seconds)

    async def refresh_positions(self) -> None:
        """Update unrealized P&L and trigger exits."""
        open_positions = [position for position in self.positions.values() if position.status == "OPEN"]
        for position in open_positions:
            market = self.scanner.markets.get(position.market_ticker)
            current_price = market.last_price_dollars if market else position.entry_price
            direction = 1.0 if position.side == "yes" else -1.0
            position.unrealized_pnl = round((current_price - position.entry_price) * position.quantity * direction, 4)

            if position.side == "yes":
                hit_stop = current_price <= position.stop_loss
                hit_target = current_price >= position.take_profit
            else:
                hit_stop = current_price >= position.stop_loss
                hit_target = current_price <= position.take_profit

            if hit_stop:
                await self.close_position(position.position_id, current_price, "STOP_LOSS")
            elif hit_target:
                await self.close_position(position.position_id, current_price, "TAKE_PROFIT")

        self._refresh_performance()

    async def close_position(self, position_id: str, exit_price: float, reason: str) -> None:
        """Close a position in paper or live mode."""
        position = self.positions[position_id]
        if position.status != "OPEN":
            return

        direction = 1.0 if position.side == "yes" else -1.0
        realized = round((exit_price - position.entry_price) * position.quantity * direction, 4)
        position.exit_price = exit_price
        position.realized_pnl = realized
        position.unrealized_pnl = 0.0
        position.exit_reason = reason
        position.closed_at = utc_now().isoformat()
        position.status = "CLOSED"

        event_type = "PAPER_CLOSE" if self.paper_trading else "LIVE_CLOSE"
        self.execution_history.appendleft(
            ExecutionRecord(
                execution_id=str(uuid.uuid4()),
                event_type=event_type,
                market_ticker=position.market_ticker,
                side=position.side,
                quantity=position.quantity,
                price=exit_price,
                signal_rating=position.signal_rating,
                pnl=realized,
                metadata={"reason": reason},
            )
        )
        self.performance.trades_closed += 1
        if realized > 0:
            self.performance.wins += 1
        elif realized < 0:
            self.performance.losses += 1
        else:
            self.performance.neutral_exits += 1
        self.logger.info("Closed %s due to %s with pnl %.4f", position.market_ticker, reason, realized)

    def _refresh_performance(self) -> None:
        """Update aggregate performance counters."""
        realized = sum(position.realized_pnl for position in self.positions.values())
        unrealized = sum(position.unrealized_pnl for position in self.positions.values() if position.status == "OPEN")
        gross = realized + unrealized
        self.performance.realized_pnl = round(realized, 4)
        self.performance.unrealized_pnl = round(unrealized, 4)
        self.performance.gross_pnl = round(gross, 4)
        self.performance.current_equity = round(gross, 4)
        self.performance.peak_equity = max(self.performance.peak_equity, self.performance.current_equity)
        drawdown = self.performance.peak_equity - self.performance.current_equity
        self.performance.max_drawdown = max(self.performance.max_drawdown, round(drawdown, 4))

    def dashboard_summary(self) -> dict[str, Any]:
        """Return a compact dashboard payload."""
        open_positions: list[dict[str, Any]] = []
        for position in self.positions.values():
            if position.status != "OPEN":
                continue
            market = self.scanner.markets.get(position.market_ticker)
            position_record = asdict(position)
            position_record["category"] = market.category if market else "other"
            position_record["market_title"] = market.title if market else position.market_ticker
            position_record["market_url"] = market.market_url if market else ""
            open_positions.append(position_record)

        recent_signals: list[dict[str, Any]] = []
        for signal in list(self.signal_history)[:12]:
            signal_record = asdict(signal)
            market = self.scanner.markets.get(signal.market_ticker)
            signal_record["category"] = market.category if market else "other"
            recent_signals.append(signal_record)

        recent_executions = [asdict(execution) for execution in list(self.execution_history)[:12]]
        ratings = Counter(signal.rating for signal in self.signal_history)
        crypto_ratings = Counter(
            signal.rating
            for signal in self.signal_history
            if (self.scanner.markets.get(signal.market_ticker) and self.scanner.markets[signal.market_ticker].category == "crypto")
        )
        return {
            "profile": self.profile_name,
            "paper_trading": self.paper_trading,
            "performance": asdict(self.performance),
            "open_positions": open_positions,
            "recent_signals": recent_signals,
            "recent_executions": recent_executions,
            "signal_mix": dict(ratings),
            "crypto_signal_mix": dict(crypto_ratings),
        }

    async def write_report(self) -> Path:
        """Write JSON and CSV performance reports."""
        timestamp = utc_now().strftime("%Y%m%d_%H%M%S")
        json_path = self.report_dir / "performance_latest.json"
        csv_path = self.report_dir / "executions_latest.csv"
        report = self.dashboard_summary()
        with open(json_path, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2)

        with open(csv_path, "w", encoding="utf-8", newline="") as handle:
            fieldnames = list(ExecutionRecord.__dataclass_fields__.keys())
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(asdict(execution) for execution in self.execution_history)

        dated_path = self.report_dir / f"performance_{timestamp}.json"
        with open(dated_path, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2)
        return json_path

    def _append_jsonl(self, path: Path, record: dict[str, Any]) -> None:
        """Append a record to JSONL."""
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, default=str) + "\n")


async def run_bot(args: argparse.Namespace) -> None:
    """CLI entrypoint that runs scanner plus bot together."""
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
        scanner = VolumeScanner(
            client,
            config,
            output_dir=args.output_dir,
            dashboard_path=args.dashboard,
        )
        bot = WhaleFollowingBot(client, scanner, config, output_dir=args.output_dir)

        if args.serve_api:
            await scanner.serve_api(host=args.host, port=args.port, bot=bot)

        await scanner.start()
        await bot.start()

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
        await bot.stop()
        await scanner.stop()
        await scanner.stop_api()


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI parser."""
    parser = argparse.ArgumentParser(description="Kalshi whale-following bot")
    parser.add_argument("--config", default="config.json", help="Path to the JSON config")
    parser.add_argument("--output-dir", default="kalshi_runtime", help="Runtime output directory")
    parser.add_argument("--dashboard", default="kalshi_scanner_dashboard.html", help="Dashboard HTML path")
    parser.add_argument("--serve-api", action="store_true", help="Serve dashboard/API while running")
    parser.add_argument("--host", default="0.0.0.0", help="Dashboard host")
    parser.add_argument("--port", default=8010, type=int, help="Dashboard port")
    parser.add_argument("--once", action="store_true", help="Run briefly for testing")
    parser.add_argument("--once-sleep", default=30, type=int, help="Seconds to stay alive in --once mode")
    return parser


def main() -> None:
    """Example CLI usage."""
    parser = build_parser()
    args = parser.parse_args()
    asyncio.run(run_bot(args))


if __name__ == "__main__":
    main()
