"""
crypto_agent.py

Crypto-specialized advisory agent for Kalshi markets.

Purpose:
  - run strict local prefilters before any LLM call
  - use OpenRouter only for high-quality crypto candidates
  - keep a decision cache to avoid wasting credits
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from openrouter_client import OpenRouterClient


UTC = timezone.utc


def utc_now() -> datetime:
    """Return current UTC datetime."""
    return datetime.now(tz=UTC)


def parse_datetime(value: str) -> Optional[datetime]:
    """Parse an ISO-like datetime string if possible."""
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        normalized = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


@dataclass(slots=True)
class AgentCandidate:
    """Snapshot of a possible crypto trade candidate."""

    market_ticker: str
    market_title: str
    event_ticker: str
    category: str
    signal_rating: str
    confidence: float
    recommended_side: str
    time_to_expiry_minutes: float | None
    dollar_notional: float
    whale_score: float
    liquidity_score: float
    spread: float
    last_yes_price: float
    notes: list[str]
    created_at: str = field(default_factory=lambda: utc_now().isoformat())


@dataclass(slots=True)
class AgentDecision:
    """Normalized decision returned by the crypto agent."""

    action: str
    size_multiplier: float
    reason: str
    confidence: float
    consulted_model: str = ""
    cache_hit: bool = False
    usage: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: utc_now().isoformat())


class CryptoTradeAgent:
    """Optional OpenRouter-backed trade validator for crypto Kalshi markets."""

    def __init__(self, config: dict[str, Any], *, output_dir: str = "kalshi_runtime") -> None:
        """Initialize the crypto trade agent."""
        self.config = config
        self.agent_cfg = config.get("llm_agent", {})
        self.enabled = bool(self.agent_cfg.get("enabled", False))
        self.mode = str(self.agent_cfg.get("mode", "advisory")).lower()
        self.output_dir = Path(output_dir)
        self.log_dir = self.output_dir / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.logger = logging.getLogger("kalshi.scanner.crypto_agent")
        if not self.logger.handlers:
            handler = logging.FileHandler(self.log_dir / "crypto_agent.log", encoding="utf-8")
            formatter = logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
            handler.setFormatter(formatter)
            self.logger.addHandler(handler)
            self.logger.addHandler(logging.StreamHandler())
            self.logger.setLevel(logging.INFO)
            self.logger.propagate = False

        self.cooldown_seconds = int(self.agent_cfg.get("cooldown_seconds", 180))
        self.max_expiry_minutes = int(self.agent_cfg.get("max_expiry_minutes", 180))
        self.min_expiry_minutes = int(self.agent_cfg.get("min_expiry_minutes", 1))
        self.min_signal_confidence = float(self.agent_cfg.get("min_signal_confidence", 0.62))
        self.min_liquidity_score = float(self.agent_cfg.get("min_liquidity_score", 45))
        self.max_spread = float(self.agent_cfg.get("max_spread", 0.08))
        self.min_dollar_notional = float(self.agent_cfg.get("min_dollar_notional", 750))
        self.require_crypto_category = bool(self.agent_cfg.get("require_crypto_category", True))
        self.require_whale_like_activity = bool(self.agent_cfg.get("require_whale_like_activity", True))
        self.allowed_ratings = set(self.agent_cfg.get("allowed_ratings", ["BUY", "STRONG_BUY", "SELL", "STRONG_SELL"]))
        self.cache: dict[str, tuple[float, AgentDecision]] = {}
        self.client: OpenRouterClient | None = None
        self._build_client()

    def _build_client(self) -> None:
        """Initialize the OpenRouter client if configured."""
        api_key = os.getenv("OPENROUTER_API_KEY", self.agent_cfg.get("api_key", ""))
        model = str(self.agent_cfg.get("model", "")).strip()
        if not self.enabled or not api_key or not model:
            return
        self.client = OpenRouterClient(
            api_key=api_key,
            model=model,
            timeout_seconds=int(self.agent_cfg.get("timeout_seconds", 20)),
            app_name="Kalshi Trading Crypto Agent",
            referer=self.agent_cfg.get("referer", "https://openrouter.ai"),
        )

    def prefilter_reason(self, candidate: AgentCandidate) -> str | None:
        """Return the reason to skip consulting the LLM, or ``None`` if allowed."""
        if not self.enabled:
            return "agent_disabled"
        if self.client is None:
            return "openrouter_not_configured"
        if candidate.signal_rating not in self.allowed_ratings:
            return "signal_rating_filtered"
        if self.require_crypto_category and candidate.category != "crypto":
            return "non_crypto_market"
        if candidate.confidence < self.min_signal_confidence:
            return "signal_confidence_too_low"
        if candidate.liquidity_score < self.min_liquidity_score:
            return "liquidity_too_low"
        if candidate.spread > self.max_spread:
            return "spread_too_wide"
        if candidate.dollar_notional < self.min_dollar_notional:
            return "notional_too_small"
        if self.require_whale_like_activity and candidate.whale_score < 50:
            return "not_whale_like"
        if candidate.time_to_expiry_minutes is None:
            return "missing_expiry"
        if candidate.time_to_expiry_minutes < self.min_expiry_minutes:
            return "expiry_too_close"
        if candidate.time_to_expiry_minutes > self.max_expiry_minutes:
            return "expiry_too_far"
        return None

    def _cache_key(self, candidate: AgentCandidate) -> str:
        """Return a stable cache key for similar nearby contexts."""
        expiry_bucket = "na" if candidate.time_to_expiry_minutes is None else str(int(candidate.time_to_expiry_minutes // 5))
        confidence_bucket = f"{candidate.confidence:.2f}"
        side = candidate.recommended_side
        return f"{candidate.market_ticker}:{expiry_bucket}:{confidence_bucket}:{side}"

    def _get_cached(self, candidate: AgentCandidate) -> AgentDecision | None:
        """Return a recent cached decision if available."""
        key = self._cache_key(candidate)
        cached = self.cache.get(key)
        if not cached:
            return None
        created_at, decision = cached
        if time.time() - created_at > self.cooldown_seconds:
            self.cache.pop(key, None)
            return None
        return AgentDecision(**{**asdict(decision), "cache_hit": True})

    def _store_cached(self, candidate: AgentCandidate, decision: AgentDecision) -> None:
        """Store a decision in the local cooldown cache."""
        self.cache[self._cache_key(candidate)] = (time.time(), decision)

    def build_candidate(self, trade: Any, signal: Any, market: Any | None) -> AgentCandidate:
        """Build a compact candidate snapshot from trade + signal + market data."""
        close_time = parse_datetime(getattr(market, "close_time", ""))
        time_to_expiry_minutes: float | None = None
        if close_time is not None:
            time_to_expiry_minutes = max(0.0, (close_time - utc_now()).total_seconds() / 60.0)
        spread = 0.0
        if market is not None:
            spread = max(0.0, float(getattr(market, "yes_ask_dollars", 0)) - float(getattr(market, "yes_bid_dollars", 0)))
        return AgentCandidate(
            market_ticker=str(getattr(trade, "market_ticker", "")),
            market_title=str(getattr(trade, "market_title", "")),
            event_ticker=str(getattr(trade, "event_ticker", "")),
            category=str(getattr(trade, "category", "other")),
            signal_rating=str(getattr(signal, "rating", "NEUTRAL")),
            confidence=float(getattr(signal, "confidence", 0.0)),
            recommended_side=str(getattr(signal, "recommended_side", "flat")),
            time_to_expiry_minutes=time_to_expiry_minutes,
            dollar_notional=float(getattr(trade, "dollar_notional", 0.0)),
            whale_score=float(getattr(trade, "whale_score", 0.0)),
            liquidity_score=float(getattr(trade, "liquidity_score", 0.0)),
            spread=spread,
            last_yes_price=float(getattr(trade, "yes_price_dollars", 0.0)),
            notes=list(getattr(signal, "notes", [])),
        )

    async def evaluate(self, trade: Any, signal: Any, market: Any | None) -> AgentDecision:
        """Evaluate a crypto trade candidate with local prefilters and optional LLM validation."""
        candidate = self.build_candidate(trade, signal, market)
        reason = self.prefilter_reason(candidate)
        if reason is not None:
            if reason in {"agent_disabled", "openrouter_not_configured", "non_crypto_market"}:
                decision = AgentDecision(
                    action="EXECUTE",
                    size_multiplier=1.0,
                    reason=reason,
                    confidence=0.0,
                )
                self._append_jsonl(candidate, decision)
                return decision
            decision = AgentDecision(
                action="SKIP",
                size_multiplier=0.0,
                reason=reason,
                confidence=0.0,
            )
            self._append_jsonl(candidate, decision)
            return decision

        cached = self._get_cached(candidate)
        if cached is not None:
            self._append_jsonl(candidate, cached)
            return cached

        assert self.client is not None
        system_prompt = (
            "You are a crypto-focused Kalshi market validator. "
            "You must respond with JSON only using keys: action, size_multiplier, reason, confidence. "
            "action must be one of EXECUTE, SKIP, WAIT, REDUCE_SIZE. "
            "Use short reasons. Favor SKIP if the setup is noisy, late, illiquid, or low quality."
        )
        result = await self.client.complete_json(
            system_prompt=system_prompt,
            user_payload={
                "task": "Evaluate whether this short-term crypto Kalshi setup deserves execution.",
                "candidate": asdict(candidate),
                "rules": {
                    "focus": "crypto only",
                    "prefer_short_expiry": True,
                    "reject_if_noise_high": True,
                    "reject_if_llm_unsure": True,
                },
            },
            temperature=float(self.agent_cfg.get("temperature", 0.1)),
            max_tokens=int(self.agent_cfg.get("max_tokens", 250)),
        )

        try:
            parsed = json.loads(result.raw_text)
        except json.JSONDecodeError:
            parsed = {
                "action": "WAIT",
                "size_multiplier": 0.0,
                "reason": f"unparseable_response:{result.raw_text[:120]}",
                "confidence": 0.0,
            }

        decision = AgentDecision(
            action=str(parsed.get("action", "WAIT")).upper(),
            size_multiplier=float(parsed.get("size_multiplier", 0.0)),
            reason=str(parsed.get("reason", "no_reason"))[:240],
            confidence=float(parsed.get("confidence", 0.0)),
            consulted_model=result.model,
            usage=result.usage,
        )
        self._store_cached(candidate, decision)
        self._append_jsonl(candidate, decision)
        return decision

    def _append_jsonl(self, candidate: AgentCandidate, decision: AgentDecision) -> None:
        """Append an advisory decision record to JSONL."""
        path = self.log_dir / "llm_decisions.jsonl"
        record = {
            "candidate": asdict(candidate),
            "decision": asdict(decision),
        }
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, default=str) + "\n")
