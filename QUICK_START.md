# Quick Start

This guide gets the Kalshi scanner running on a VPS in a few minutes.

Working folder:

`/root/clawtrading-one/kalshi_vps_system`

## 1. Install

```bash
cd /root/clawtrading-one/kalshi_vps_system
chmod +x setup.sh
./setup.sh
```

The setup script will:

- create `.venv-kalshi`
- install `aiohttp` and `cryptography`
- create `.env.kalshi`
- create `kalshi_runtime/`
- run a basic verification

## 2. Add Credentials

Edit `.env.kalshi`:

```bash
KALSHI_API_KEY_ID=your_api_key_id
KALSHI_PRIVATE_KEY_PATH=/secure/path/to/private_key.pem
KALSHI_BASE_URL=https://demo-api.kalshi.co/trade-api/v2
KALSHI_WS_URL=wss://demo-api.kalshi.co/trade-api/ws/v2
```

Keep the key file outside the repo if possible.

## 3. Start The Scanner

```bash
source .venv-kalshi/bin/activate
set -a
source .env.kalshi
set +a
python kalshi_volume_scanner.py --config config.json --serve-api --dashboard kalshi_scanner_dashboard.html
```

Open:

```text
http://YOUR_VPS_IP:8010
```

## 4. Start Scanner + Bot

Paper mode is enabled by default in `config.json`.

```bash
source .venv-kalshi/bin/activate
set -a
source .env.kalshi
set +a
python whale_following_bot.py --config config.json --serve-api --dashboard kalshi_scanner_dashboard.html
```

## 5. Quick Checks

- dashboard loads
- latest trades begin populating
- top markets list updates
- `kalshi_runtime/logs/trades.jsonl` grows
- `kalshi_runtime/snapshots/scanner_state.json` updates

## Default Runtime Files

- `kalshi_runtime/logs/scanner.log`
- `kalshi_runtime/logs/trades.jsonl`
- `kalshi_runtime/logs/whales.jsonl`
- `kalshi_runtime/logs/signals.jsonl`
- `kalshi_runtime/reports/performance_latest.json`
- `kalshi_runtime/exports/kalshi_trades_*.csv`

## Fast Command Reference

Smoke test:

```bash
python kalshi_volume_scanner.py --config config.json --once --once-sleep 20
```

Bot smoke test:

```bash
python whale_following_bot.py --config config.json --once --once-sleep 30
```

## Preset Examples

Default preset behavior:

- scan every 15 seconds
- log trades above `$1,000`
- flag whales above `$2,500`
- use `whale_follower` profile

Aggressive mode:

1. open `config.json`
2. copy the `aggressive` preset values into the `scanner` block
3. set `bot.active_profile` to `aggressive_trader`

Conservative mode:

1. raise thresholds
2. keep paper mode enabled
3. use `conservative_trader`

## Case Studies

### Case 1: Research-Only VPS

Use scanner only:

- keep bot turned off
- export CSV nightly
- analyze whale clusters offline

Recommended:

- `python kalshi_volume_scanner.py --serve-api`

### Case 2: Paper Trading Validation

Use scanner plus bot:

- keep `paper_trading: true`
- review `performance_latest.json`
- compare signals against market resolution behavior

Recommended:

- `python whale_following_bot.py --serve-api`

### Case 3: High-Threshold Whale Focus

Change:

- `scanner.volume_threshold = 5000`
- `scanner.whale_threshold = 10000`

This reduces noise and focuses on large prints.

## Common Issues

### Auth errors

Usually caused by:

- wrong API key ID
- wrong key path
- environment mismatch between demo and production

### Dashboard opens but no data

Usually caused by:

- scanner not started with `--serve-api`
- reverse proxy pointing to the wrong port
- stale browser base URL in the dashboard input

### Reconnect count rises

Check:

- VPS network quality
- proxy timeouts
- endpoint environment

### Orders not executing

By default, the bot runs in paper mode. If you switch to live mode, verify your account permissions and order semantics first.

## Safer First Run

Recommended order:

1. run `./setup.sh`
2. run scanner smoke test
3. run full scanner for 30-60 minutes
4. run bot in paper mode
5. inspect reports
6. only then consider live execution
