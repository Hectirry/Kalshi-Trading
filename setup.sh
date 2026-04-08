#!/usr/bin/env bash

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${PROJECT_DIR}/.venv-kalshi"
ENV_FILE="${PROJECT_DIR}/.env.kalshi"
RUNTIME_DIR="${PROJECT_DIR}/kalshi_runtime"
PYTHON_BIN=""
OS_NAME=""

print_banner() {
  cat <<'EOF'
========================================================
 Kalshi Volume Scanner Setup
========================================================
EOF
}

info() {
  printf '[INFO] %s\n' "$1"
}

warn() {
  printf '[WARN] %s\n' "$1"
}

fail() {
  printf '[ERROR] %s\n' "$1" >&2
  exit 1
}

detect_os() {
  case "$(uname -s)" in
    Linux*) OS_NAME="linux" ;;
    Darwin*) OS_NAME="macos" ;;
    MINGW*|MSYS*|CYGWIN*) OS_NAME="windows" ;;
    *) OS_NAME="unknown" ;;
  esac
  info "Detected OS: ${OS_NAME}"
}

find_python() {
  if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3)"
  elif command -v python >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python)"
  else
    fail "Python 3.8+ is required but was not found."
  fi

  "${PYTHON_BIN}" - <<'PY'
import sys
if sys.version_info < (3, 8):
    raise SystemExit("Python 3.8+ is required.")
print(f"Python version OK: {sys.version.split()[0]}")
PY
}

create_directories() {
  mkdir -p "${RUNTIME_DIR}/logs" "${RUNTIME_DIR}/exports" "${RUNTIME_DIR}/reports" "${RUNTIME_DIR}/snapshots"
  info "Created runtime directories under ${RUNTIME_DIR}"
}

create_venv() {
  if [[ ! -d "${VENV_DIR}" ]]; then
    info "Creating virtual environment at ${VENV_DIR}"
    "${PYTHON_BIN}" -m venv "${VENV_DIR}"
  else
    info "Reusing existing virtual environment at ${VENV_DIR}"
  fi
}

venv_python() {
  if [[ "${OS_NAME}" == "windows" ]]; then
    printf '%s\n' "${VENV_DIR}/Scripts/python.exe"
  else
    printf '%s\n' "${VENV_DIR}/bin/python"
  fi
}

venv_pip() {
  if [[ "${OS_NAME}" == "windows" ]]; then
    printf '%s\n' "${VENV_DIR}/Scripts/pip.exe"
  else
    printf '%s\n' "${VENV_DIR}/bin/pip"
  fi
}

install_dependencies() {
  local pip_bin
  pip_bin="$(venv_pip)"
  info "Upgrading pip and installing dependencies"
  "${pip_bin}" install --upgrade pip
  "${pip_bin}" install aiohttp cryptography
}

create_env_file() {
  if [[ ! -f "${ENV_FILE}" ]]; then
    cat > "${ENV_FILE}" <<'EOF'
KALSHI_API_KEY_ID=
KALSHI_PRIVATE_KEY_PATH=
KALSHI_BASE_URL=https://demo-api.kalshi.co/trade-api/v2
KALSHI_WS_URL=wss://demo-api.kalshi.co/trade-api/ws/v2
EOF
    info "Created ${ENV_FILE}"
  else
    info "Keeping existing ${ENV_FILE}"
  fi
}

prompt_for_secrets() {
  if [[ -n "${KALSHI_API_KEY_ID:-}" && -n "${KALSHI_PRIVATE_KEY_PATH:-}" ]]; then
    info "Using Kalshi credentials already present in the environment."
    return
  fi

  printf '\nKalshi credentials are required for authenticated scanning.\n'
  read -r -p "Enter Kalshi API key ID (leave blank to skip): " entered_key
  read -r -p "Enter private key path (leave blank to skip): " entered_key_path

  if [[ -n "${entered_key}" ]]; then
    perl -0pi -e "s#^KALSHI_API_KEY_ID=.*#KALSHI_API_KEY_ID=${entered_key}#m" "${ENV_FILE}"
  fi
  if [[ -n "${entered_key_path}" ]]; then
    perl -0pi -e "s#^KALSHI_PRIVATE_KEY_PATH=.*#KALSHI_PRIVATE_KEY_PATH=${entered_key_path}#m" "${ENV_FILE}"
  fi
}

load_env_file() {
  if [[ -f "${ENV_FILE}" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "${ENV_FILE}"
    set +a
  fi
}

verify_files() {
  [[ -f "${PROJECT_DIR}/config.json" ]] || fail "config.json is missing."
  [[ -f "${PROJECT_DIR}/kalshi_volume_scanner.py" ]] || fail "kalshi_volume_scanner.py is missing."
  [[ -f "${PROJECT_DIR}/whale_following_bot.py" ]] || fail "whale_following_bot.py is missing."
  [[ -f "${PROJECT_DIR}/kalshi_scanner_dashboard.html" ]] || fail "kalshi_scanner_dashboard.html is missing."
}

test_python_imports() {
  local py_bin
  py_bin="$(venv_python)"
  info "Verifying Python imports"
  "${py_bin}" - <<'PY'
import json
from pathlib import Path

import aiohttp
import cryptography

cfg = json.loads(Path("config.json").read_text(encoding="utf-8"))
assert "scanner" in cfg
assert "bot" in cfg
print("Import and config verification succeeded.")
PY
}

test_kalshi_connection() {
  local py_bin
  py_bin="$(venv_python)"

  if [[ -z "${KALSHI_API_KEY_ID:-}" || -z "${KALSHI_PRIVATE_KEY_PATH:-}" ]]; then
    warn "Skipping authenticated Kalshi connection test because credentials are not set."
    return
  fi

  if [[ ! -f "${KALSHI_PRIVATE_KEY_PATH}" ]]; then
    warn "Skipping authenticated test because private key file was not found: ${KALSHI_PRIVATE_KEY_PATH}"
    return
  fi

  info "Testing authenticated Kalshi API access"
  "${py_bin}" - <<'PY'
import asyncio
import json
import os

from kalshi_volume_scanner import KalshiAPIClient

async def main() -> None:
    client = KalshiAPIClient(
        api_key_id=os.environ["KALSHI_API_KEY_ID"],
        private_key_path=os.environ["KALSHI_PRIVATE_KEY_PATH"],
        base_url=os.environ.get("KALSHI_BASE_URL", "https://demo-api.kalshi.co/trade-api/v2"),
        ws_url=os.environ.get("KALSHI_WS_URL", "wss://demo-api.kalshi.co/trade-api/ws/v2"),
    )
    async with client:
        payload = await client.health_check()
        print(json.dumps(payload, indent=2))

asyncio.run(main())
PY
}

show_next_steps() {
  local py_bin
  py_bin="$(venv_python)"
  cat <<EOF

Setup verification complete.

Next steps:
  1. Review ${ENV_FILE} and confirm KALSHI_API_KEY_ID / KALSHI_PRIVATE_KEY_PATH.
  2. Activate the environment:
     source "${VENV_DIR}/bin/activate"
  3. Start the scanner with dashboard:
     ${py_bin} "${PROJECT_DIR}/kalshi_volume_scanner.py" --config "${PROJECT_DIR}/config.json" --serve-api --dashboard "${PROJECT_DIR}/kalshi_scanner_dashboard.html"
  4. Or start scanner + bot together:
     ${py_bin} "${PROJECT_DIR}/whale_following_bot.py" --config "${PROJECT_DIR}/config.json" --serve-api --dashboard "${PROJECT_DIR}/kalshi_scanner_dashboard.html"
  5. Open the dashboard:
     http://YOUR_VPS_IP:8010

Security notes:
  - Keep your private key outside the repository when possible.
  - Use environment variables or ${ENV_FILE}; do not hardcode secrets into config.json.
  - For internet-facing VPS deployments, put the dashboard behind Nginx and basic auth or a VPN.
EOF
}

main() {
  cd "${PROJECT_DIR}"
  print_banner
  detect_os
  find_python
  verify_files
  create_directories
  create_venv
  install_dependencies
  create_env_file
  prompt_for_secrets
  load_env_file
  test_python_imports
  test_kalshi_connection
  show_next_steps
}

main "$@"
