# Kalshi Volume Scanner System

This subsystem now lives in its own workspace folder:

`/root/Kalshi Trading`

Recommended GitHub repository name:

`Kalshi-Trading`

GitHub does not allow spaces in repository names, so use `Kalshi-Trading` as the remote repo name even though the VPS folder is named `Kalshi Trading`.

This repository now includes a standalone Kalshi market-monitoring and whale-following subsystem built for VPS deployment. It is designed to run 24/7, stream or poll Kalshi market activity, identify large directional trades, rank markets by liquidity and whale flow, generate structured trading signals, and optionally place trades through Kalshi's authenticated trading API.

The implementation is intentionally self-contained so it does not interfere with the existing Binance-focused code in this repository.

## Included Deliverables

- `kalshi_volume_scanner.py`
- `whale_following_bot.py`
- `kalshi_scanner_dashboard.html`
- `config.json`
- `setup.sh`
- `QUICK_START.md`

## What The System Does

### Scanner

- Connects to Kalshi REST and WebSocket endpoints
- Normalizes live trade events
- Applies configurable volume and whale thresholds
- Calculates a practical liquidity score per market
- Maintains rolling state for latest trades, whale alerts, top markets, and hourly volume
- Exports tracked trade data to CSV
- Writes JSON snapshots for the dashboard
- Exposes an optional `aiohttp` API for control and visualization

### Whale-Following Bot

- Consumes the same trade stream produced by the scanner
- Tracks directional order-flow imbalance
- Produces five signal levels:
  - `STRONG_BUY`
  - `BUY`
  - `NEUTRAL`
  - `SELL`
  - `STRONG_SELL`
- Opens paper or live positions
- Manages stop loss and take profit levels
- Tracks realized and unrealized P&L
- Writes JSON and CSV reports for review

### Dashboard

- Single-file responsive HTML dashboard
- Uses Chart.js via CDN
- Displays:
  - latest 20 trades
  - whale-active markets
  - hourly volume chart
  - signal distribution chart
  - open positions
  - runtime controls

## Architecture

The subsystem is split into two Python programs:

### `kalshi_volume_scanner.py`

Primary responsibilities:

- API authentication
- WebSocket handling
- market refresh
- trade normalization
- whale detection
- liquidity scoring
- dashboard API
- export and snapshot writing

Primary classes:

- `KalshiAPIClient`
- `VolumeScanner`
- `Trade`
- `Market`
- `WhaleAlert`

### `whale_following_bot.py`

Primary responsibilities:

- signal generation
- position sizing
- paper/live execution path
- stop loss / take profit logic
- performance tracking
- report generation

Primary classes:

- `WhaleFollowingBot`
- `TradingSignal`
- `Position`
- `ExecutionRecord`
- `PerformanceSnapshot`

## Kalshi API Notes

This code was built around Kalshi's official documentation for the current REST and WebSocket API family.

Important points:

- REST authentication uses RSA-PSS signatures
- the code signs requests using:
  - timestamp
  - HTTP method
  - request path
- authenticated WebSocket connections use the same signed header family
- public market endpoints can often be accessed without auth, but live trading and portfolio access require credentials

Official sources used for implementation:

- https://docs.kalshi.com/getting_started
- https://docs.kalshi.com/python-sdk/api/MarketsApi
- https://docs.kalshi.com/fix/index

The market URL template in `config.json` is configurable because public frontend URL patterns can change independently of the API.

## Requirements

- Python 3.8+
- `aiohttp`
- `cryptography`
- Kalshi API key ID
- Kalshi private key PEM path

## Installation

Run:

```bash
cd "/root/Kalshi Trading"
chmod +x setup.sh
./setup.sh
```

What the script does:

- detects OS
- locates Python 3.8+
- creates `.venv-kalshi`
- installs dependencies
- creates `kalshi_runtime/`
- creates `.env.kalshi`
- optionally prompts for Kalshi credentials
- tests imports
- optionally tests authenticated connectivity

## Environment Variables

The code reads credentials from environment variables first.

```bash
export KALSHI_API_KEY_ID="your-key-id"
export KALSHI_PRIVATE_KEY_PATH="/secure/path/to/kalshi-private-key.pem"
export KALSHI_BASE_URL="https://demo-api.kalshi.co/trade-api/v2"
export KALSHI_WS_URL="wss://demo-api.kalshi.co/trade-api/ws/v2"
```

You can also store them in `.env.kalshi`, which `setup.sh` creates.

## Running The Scanner

### Scanner Only

```bash
cd "/root/Kalshi Trading"
source .venv-kalshi/bin/activate
set -a
source .env.kalshi
set +a
python kalshi_volume_scanner.py --config config.json --serve-api --dashboard kalshi_scanner_dashboard.html
```

### Scanner And Bot Together

```bash
cd "/root/Kalshi Trading"
source .venv-kalshi/bin/activate
set -a
source .env.kalshi
set +a
python whale_following_bot.py --config config.json --serve-api --dashboard kalshi_scanner_dashboard.html
```

### Smoke Test

```bash
cd "/root/Kalshi Trading"
source .venv-kalshi/bin/activate
set -a
source .env.kalshi
set +a
python kalshi_volume_scanner.py --config config.json --once --once-sleep 20
python whale_following_bot.py --config config.json --once --once-sleep 30
```

## Dashboard API

When `--serve-api` is enabled, the scanner exposes:

- `GET /`
- `GET /api/state`
- `GET /api/trades`
- `GET /api/markets`
- `GET /api/volume`
- `GET /api/export/csv`
- `POST /api/control/start`
- `POST /api/control/stop`
- `POST /api/control/config`

The dashboard uses these endpoints directly.

## Config Overview

`config.json` is the main operator control surface.

Top-level sections:

- `api`
- `scanner`
- `dashboard`
- `logging`
- `output`
- `presets`
- `bot`
- `alerts`
- `market_filters`
- `strategies`
- `security`

### Presets

- `default`
- `aggressive`
- `conservative`
- `ultra_whale`

These are reference bundles. The current code reads the main `scanner` and `bot` blocks directly, so the usual workflow is:

1. choose a preset
2. copy its values into `scanner` and `bot.active_profile`
3. refine per environment

### Bot Profiles

- `whale_follower`
- `aggressive_trader`
- `conservative_trader`

These control:

- paper/live mode
- confidence floor
- categories
- sizing
- max open positions
- stop loss
- take profit
- refresh cadence

## Liquidity Score

The liquidity score is a practical 0-100 composite, not an exchange-native value.

Inputs:

- yes-side spread
- market dollar volume
- open interest
- raw volume

The formula intentionally favors:

- tighter spreads
- larger dollar turnover
- healthier open interest

This is useful for ranking rather than for audit-grade market microstructure analysis.

## Whale Detection

A trade becomes whale-tagged when its computed dollar notional exceeds `scanner.whale_threshold`.

The system also keeps a separate `scanner.volume_threshold` for logging and table surfacing. That lets you:

- log medium-sized trades above `$1,000`
- reserve the whale label for larger trades above `$2,500` or higher

## Signal Logic

Signals are generated from recent per-market trade memory.

Inputs include:

- yes-flow versus no-flow imbalance
- whale-trade density
- recency-weighted whale score
- market liquidity

Output ratings:

- `STRONG_BUY`
- `BUY`
- `NEUTRAL`
- `SELL`
- `STRONG_SELL`

The bot only acts when:

- auto-execution is enabled
- the confidence is above the profile threshold
- the signal is directional
- the bot is under its open-position cap

## Position Management

Every position stores:

- market ticker
- side
- quantity
- entry price
- stop loss
- take profit
- realized P&L
- unrealized P&L
- open/closed timestamps

The background risk loop checks open positions on a fixed schedule and closes when:

- stop loss is hit
- take profit is hit

At the moment, the implemented close path is fully complete for paper trading and reporting. For live production exits, you should verify the exact order semantics permitted in your Kalshi environment before switching off paper mode.

## Production Recommendations

Start in paper mode first.

Recommended rollout:

1. run scanner only
2. validate trade ingestion and hourly volume
3. run bot in paper mode
4. review reports and signal mix
5. validate order payload assumptions against your Kalshi account permissions
6. enable live execution only after end-to-end paper confidence

## VPS Deployment

### Minimal Layout

```text
/root/Kalshi Trading/
  config.json
  .env.kalshi
  kalshi_volume_scanner.py
  whale_following_bot.py
  kalshi_scanner_dashboard.html
  kalshi_runtime/
```

### Systemd Example

Create `/etc/systemd/system/kalshi-scanner.service`:

```ini
[Unit]
Description=Kalshi Volume Scanner
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=/root/Kalshi Trading
EnvironmentFile=/root/Kalshi Trading/.env.kalshi
ExecStart=/root/Kalshi Trading/.venv-kalshi/bin/python /root/Kalshi Trading/whale_following_bot.py --config /root/Kalshi Trading/config.json --serve-api --dashboard /root/Kalshi Trading/kalshi_scanner_dashboard.html
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable kalshi-scanner
sudo systemctl start kalshi-scanner
sudo systemctl status kalshi-scanner
```

## Reverse Proxy

For internet-facing deployment, put the dashboard behind Nginx or Caddy.

Recommended protections:

- IP allowlist
- basic auth
- TLS
- VPN or private subnet

## File Outputs

Runtime output is written under `kalshi_runtime/`:

- `logs/scanner.log`
- `logs/trades.jsonl`
- `logs/whales.jsonl`
- `logs/signals.jsonl`
- `logs/bot.log`
- `reports/performance_latest.json`
- `reports/executions_latest.csv`
- `snapshots/scanner_state.json`
- `exports/kalshi_trades_*.csv`

## Example Python Usage

### Direct Scanner Usage

```python
import asyncio
import json
import os

from kalshi_volume_scanner import KalshiAPIClient, VolumeScanner


async def main() -> None:
    config = json.load(open("config.json", "r", encoding="utf-8"))
    async with KalshiAPIClient(
        api_key_id=os.environ["KALSHI_API_KEY_ID"],
        private_key_path=os.environ["KALSHI_PRIVATE_KEY_PATH"],
    ) as client:
        scanner = VolumeScanner(client, config)
        await scanner.start()
        await asyncio.sleep(60)
        await scanner.export_to_csv()
        await scanner.stop()


asyncio.run(main())
```

### Direct Bot Usage

```python
import asyncio
import json
import os

from kalshi_volume_scanner import KalshiAPIClient, VolumeScanner
from whale_following_bot import WhaleFollowingBot


async def main() -> None:
    config = json.load(open("config.json", "r", encoding="utf-8"))
    async with KalshiAPIClient(
        api_key_id=os.environ["KALSHI_API_KEY_ID"],
        private_key_path=os.environ["KALSHI_PRIVATE_KEY_PATH"],
    ) as client:
        scanner = VolumeScanner(client, config)
        bot = WhaleFollowingBot(client, scanner, config)
        await scanner.start()
        await bot.start()
        await asyncio.sleep(180)
        await bot.stop()
        await scanner.stop()


asyncio.run(main())
```

## Troubleshooting

### Authentication Fails

Check:

- `KALSHI_API_KEY_ID`
- `KALSHI_PRIVATE_KEY_PATH`
- private key file permissions
- whether your account is configured for the selected environment

### WebSocket Reconnects Frequently

Check:

- VPS outbound connectivity
- TLS interception
- Kalshi environment choice
- idle timeouts from a reverse proxy

### No Trades Appear

Possible reasons:

- the subscribed market feed is quiet
- environment mismatch between credentials and endpoint
- the WebSocket subscription was rejected
- thresholds are too high

### Dashboard Loads But Shows Errors

Check:

- whether `--serve-api` is enabled
- whether the browser is pointing to the right host and port
- CORS or reverse proxy path rewriting issues

### CSV Export Works But Reports Are Empty

That usually means the scanner is receiving market updates but the bot has not opened positions yet due to:

- paper trading still enabled but no directional signal met confidence threshold
- category filters excluding active markets
- `max_open_positions` already reached

## Security Guidance

- Do not commit secrets into `config.json`
- prefer environment variables or `.env.kalshi`
- restrict read access to the private key PEM
- avoid exposing the control API directly to the public internet
- keep paper mode enabled until live order behavior is validated

## Known Limitations

- Live opening orders are implemented, but live closing workflows should be validated against your exact Kalshi account and order permissions before production use
- The dashboard is static HTML plus the scanner API; it does not include authentication by itself
- Market frontend URLs are configurable because public website routing can change independently of the API
- Strategy logic is heuristic and should be calibrated with your own research before risking capital

## Safe Validation Path

Recommended validation sequence:

1. `./setup.sh`
2. run scanner in `--once` mode
3. run scanner full-time without bot
4. run bot in paper mode for several sessions
5. inspect `kalshi_runtime/reports/performance_latest.json`
6. compare paper entries to live market behavior
7. enable live execution only after manual review

## Source References

Official Kalshi documentation used during implementation:

- https://docs.kalshi.com/getting_started
- https://docs.kalshi.com/python-sdk/api/MarketsApi
- https://docs.kalshi.com/fix/index

Where the code makes an inference rather than using an explicit spec, the main example is the default public market URL template in `config.json`.

## GitHub Publish

Use a GitHub repo name without spaces, for example:

`Kalshi-Trading`

From the VPS:

```bash
cd "/root/Kalshi Trading"
git remote add origin https://github.com/Hectirry/Kalshi-Trading.git
git push -u origin main
```
