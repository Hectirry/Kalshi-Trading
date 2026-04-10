# Work History

This file keeps a compact implementation history for the `Kalshi Trading` VPS project so future systems can reuse context without depending on chat history.

## 2026-04-08

- Confirmed the project now lives at `/root/Kalshi Trading`.
- Corrected documentation and runtime commands in `README.md` and `QUICK_START.md` to use the real VPS path.
- Fixed `.env.kalshi` usage and validated local private key loading.
- Verified scanner API was serving on port `8010`.
- Improved the dashboard with:
  - market search
  - market selector
  - selected-market detail card
  - more readable titles for ticker-like market names
- Reviewed runtime behavior and found the scanner was live but the bot logic was too permissive.
- Investigated missing whales and confirmed the current tape had no trades above the configured absolute whale threshold.
- Added relative-whale detection support in the scanner so unusually large trades can still surface on quieter tapes.
- Fixed broken `Open` links by switching market detail URLs to stable event-detail API URLs based on `event_ticker`.
- Began the next iteration toward a crypto-specialized architecture with:
  - local prefilters before any LLM call
  - OpenRouter-backed optional validation
  - a plan to focus first on crypto Kalshi markets and short expiries
- Added `openrouter_client.py` as a minimal async client for OpenRouter chat completions.
- Added `crypto_agent.py` as the first crypto-specialized advisory layer with:
  - strict local prefilters
  - expiry filtering
  - liquidity/spread/notional gates
  - cooldown cache to reduce repeated credit usage
  - JSONL logging of LLM decisions
- Integrated the crypto agent into `whale_following_bot.py` as an optional validator.
- Added `llm_agent` configuration to `config.json`.
- Kept the OpenRouter path disabled by default so the bot still works without any LLM credentials.
- Converted the dashboard toward a crypto-only operating view:
  - crypto-only market selector
  - crypto-only top-market list
  - crypto-only tape
  - crypto-specific headings and copy
- Added dedicated backend payload fields for:
  - `scanner.crypto_volume_by_hour`
  - `bot.crypto_signal_mix`
- Enriched dashboard position/signal payloads with market category metadata so crypto positions can render correctly.

## In Progress

- Improve crypto-only filtering and expiry-aware logic before the agent is queried.
- Add external crypto confirmation data sources such as Binance and/or Hyperliquid in a later iteration.
