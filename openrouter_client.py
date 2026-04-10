"""
openrouter_client.py

Minimal async OpenRouter client for advisory trade-validation calls.
The model runs remotely; this module only performs HTTP requests from the VPS.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import aiohttp


OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"


@dataclass(slots=True)
class OpenRouterResult:
    """Normalized OpenRouter completion result."""

    raw_text: str
    model: str
    usage: dict[str, Any]
    raw_response: dict[str, Any]


class OpenRouterClient:
    """Small async client for OpenRouter chat completions."""

    def __init__(
        self,
        api_key: str,
        *,
        model: str,
        timeout_seconds: int = 20,
        base_url: str = OPENROUTER_URL,
        app_name: str = "Kalshi Trading",
        referer: str = "",
    ) -> None:
        """Initialize the OpenRouter client."""
        self.api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.base_url = base_url
        self.app_name = app_name
        self.referer = referer
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> "OpenRouterClient":
        """Enter async context."""
        await self.open()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        """Exit async context."""
        await self.close()

    async def open(self) -> None:
        """Open the shared session if needed."""
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
            self._session = aiohttp.ClientSession(timeout=timeout)

    async def close(self) -> None:
        """Close the shared session."""
        if self._session and not self._session.closed:
            await self._session.close()

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_payload: dict[str, Any],
        temperature: float = 0.1,
        max_tokens: int = 300,
    ) -> OpenRouterResult:
        """Request a completion and return the raw text plus metadata."""
        await self.open()
        assert self._session is not None

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": self.referer or "https://openrouter.ai",
            "X-Title": self.app_name,
        }
        payload = {
            "model": self.model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=True)},
            ],
        }

        async with self._session.post(self.base_url, headers=headers, json=payload) as response:
            text = await response.text()
            if response.status >= 400:
                raise RuntimeError(f"OpenRouter request failed: {response.status} {text}")
            data = json.loads(text)
            choices = data.get("choices", [])
            content = ""
            if choices:
                content = str(choices[0].get("message", {}).get("content", "")).strip()
            return OpenRouterResult(
                raw_text=content,
                model=str(data.get("model", self.model)),
                usage=dict(data.get("usage", {})),
                raw_response=data,
            )
