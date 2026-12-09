#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

VENV_DIR="$SCRIPT_DIR/.venv"
VENV_PYTHON="$VENV_DIR/bin/python"
VENV_PIP="$VENV_DIR/bin/pip"
OLLAMA_PID=""
BOT_PID=""

usage() {
  cat <<'EOF'
Usage: ./start.sh [OPTION]

Single-command launcher for FB-Marketplace-Bot.

Options:
  (no args)   Ensure .venv, Playwright Chromium, and Ollama are ready, then start the bot
  --login     Open a visible Chromium window to log into Facebook and persist the session
  --check     Validate .venv, Python imports, config/.env, Playwright, and Ollama without starting the bot
  --help, -h  Show this help message
EOF
}

cleanup() {
  local exit_code=$?
  if [[ -n "$BOT_PID" ]] && kill -0 "$BOT_PID" 2>/dev/null; then
    echo "[start.sh] Stopping bot (PID $BOT_PID)..."
    kill -INT "$BOT_PID" 2>/dev/null || true
    wait "$BOT_PID" 2>/dev/null || true
  fi
  if [[ -n "$OLLAMA_PID" ]] && kill -0 "$OLLAMA_PID" 2>/dev/null; then
    echo "[start.sh] Stopping background Ollama server (PID $OLLAMA_PID)..."
    kill -TERM "$OLLAMA_PID" 2>/dev/null || true
    wait "$OLLAMA_PID" 2>/dev/null || true
  fi
  exit "$exit_code"
}
trap cleanup INT TERM EXIT

find_python() {
  if command -v python3.12 >/dev/null 2>&1; then
    command -v python3.12
  elif [[ -x "/opt/homebrew/bin/python3.12" ]]; then
    echo "/opt/homebrew/bin/python3.12"
  elif [[ -x "/opt/homebrew/bin/python3" ]]; then
    echo "/opt/homebrew/bin/python3"
  elif command -v python3 >/dev/null 2>&1; then
    command -v python3
  else
    echo "Error: python3 not found. Install Python 3.12+ (e.g. 'brew install python@3.12')." >&2
    exit 1
  fi
}

load_env_defaults() {
  OLLAMA_MODEL_DEFAULT="qwen3.5:35b-a3b"
  OLLAMA_BASE_URL_DEFAULT="http://127.0.0.1:11435/v1"
  OLLAMA_KEEP_ALIVE_DEFAULT="2m"
  if [[ -f "$SCRIPT_DIR/.env" ]]; then
    local val
    val="$(grep -E '^OLLAMA_MODEL=' "$SCRIPT_DIR/.env" | tail -n 1 | cut -d '=' -f2- | tr -d '"' | tr -d "'" || true)"
    if [[ -n "$val" ]]; then
      OLLAMA_MODEL_DEFAULT="$val"
    fi
    val="$(grep -E '^OLLAMA_BASE_URL=' "$SCRIPT_DIR/.env" | tail -n 1 | cut -d '=' -f2- | tr -d '"' | tr -d "'" || true)"
    if [[ -n "$val" ]]; then
      OLLAMA_BASE_URL_DEFAULT="$val"
    fi
    val="$(grep -E '^OLLAMA_KEEP_ALIVE=' "$SCRIPT_DIR/.env" | tail -n 1 | cut -d '=' -f2- | tr -d '"' | tr -d "'" || true)"
    if [[ -n "$val" ]]; then
      OLLAMA_KEEP_ALIVE_DEFAULT="$val"
    fi
  fi
  OLLAMA_MODEL="${OLLAMA_MODEL:-$OLLAMA_MODEL_DEFAULT}"
  OLLAMA_BASE_URL="${OLLAMA_BASE_URL:-$OLLAMA_BASE_URL_DEFAULT}"
  OLLAMA_KEEP_ALIVE="${OLLAMA_KEEP_ALIVE:-$OLLAMA_KEEP_ALIVE_DEFAULT}"

  # Derive host:port from OLLAMA_BASE_URL (e.g. http://127.0.0.1:11435/v1 -> 127.0.0.1:11435)
  local stripped="${OLLAMA_BASE_URL#http://}"
  stripped="${stripped#https://}"
  OLLAMA_HOST_PORT="${stripped%%/*}"
  if [[ "$OLLAMA_HOST_PORT" != *:* ]]; then
    OLLAMA_HOST_PORT="${OLLAMA_HOST_PORT}:11435"
  fi
  export OLLAMA_HOST="$OLLAMA_HOST_PORT"
  export OLLAMA_MODELS="${OLLAMA_MODELS:-$SCRIPT_DIR/data/ollama_models}"
  export OLLAMA_KEEP_ALIVE
}

ensure_venv() {
  if [[ ! -x "$VENV_PYTHON" ]]; then
    local py
    py="$(find_python)"
    echo "[start.sh] Creating virtual environment at $VENV_DIR using $py..."
    "$py" -m venv "$VENV_DIR"
  fi

  if ! "$VENV_PYTHON" -c "import fb_bot, telegram, openai, playwright, pydantic, dotenv, PIL" >/dev/null 2>&1; then
    echo "[start.sh] Installing Python dependencies into .venv..."
    "$VENV_PIP" install --upgrade pip >/dev/null
    if [[ -f "$SCRIPT_DIR/requirements.txt" ]]; then
      "$VENV_PIP" install -r "$SCRIPT_DIR/requirements.txt"
    fi
    "$VENV_PIP" install -e "$SCRIPT_DIR" --no-build-isolation --no-deps
  fi
}

playwright_chromium_installed() {
  local cache_dir="${PLAYWRIGHT_BROWSERS_PATH:-$HOME/Library/Caches/ms-playwright}"
  if [[ -d "$cache_dir" ]] && find "$cache_dir" -maxdepth 2 -type d -name 'chromium-*' 2>/dev/null | grep -q .; then
    return 0
  fi
  return 1
}

ensure_playwright_chromium() {
  if ! playwright_chromium_installed; then
    echo "[start.sh] Installing Playwright Chromium browser..."
    "$VENV_PYTHON" -m playwright install chromium
  fi
}

ollama_is_listening() {
  curl -fsS --max-time 2 "http://${OLLAMA_HOST_PORT}/api/tags" >/dev/null 2>&1
}

ensure_ollama_ready() {
  if ! command -v ollama >/dev/null 2>&1; then
    if command -v brew >/dev/null 2>&1; then
      echo "[start.sh] Ollama not found. Installing via Homebrew..."
      brew install ollama
    else
      echo "Error: Ollama is not installed and Homebrew was not found. Install Ollama from https://ollama.com." >&2
      exit 1
    fi
  fi

  mkdir -p "$OLLAMA_MODELS"

  if ! ollama_is_listening; then
    echo "[start.sh] Starting isolated 'ollama serve' on $OLLAMA_HOST_PORT (models: $OLLAMA_MODELS, keep_alive: $OLLAMA_KEEP_ALIVE)..."
    OLLAMA_HOST="$OLLAMA_HOST_PORT" OLLAMA_MODELS="$OLLAMA_MODELS" OLLAMA_KEEP_ALIVE="$OLLAMA_KEEP_ALIVE" \
      ollama serve >/tmp/fb_bot_ollama.log 2>&1 &
    OLLAMA_PID=$!
    local attempts=0
    while ! ollama_is_listening; do
      attempts=$((attempts + 1))
      if [[ "$attempts" -ge 30 ]]; then
        echo "Error: Ollama failed to start on $OLLAMA_HOST_PORT. Check /tmp/fb_bot_ollama.log." >&2
        exit 1
      fi
      sleep 1
    done
  fi

  if ! OLLAMA_HOST="$OLLAMA_HOST_PORT" ollama list 2>/dev/null | awk '{print $1}' | grep -Fxq "$OLLAMA_MODEL"; then
    echo "[start.sh] Pulling Ollama model '$OLLAMA_MODEL' into $OLLAMA_MODELS (this may take a while on first run)..."
    OLLAMA_HOST="$OLLAMA_HOST_PORT" ollama pull "$OLLAMA_MODEL"
  fi
}

run_check() {
  load_env_defaults
  echo "=== FB-Marketplace-Bot Environment Check ==="

  if [[ -x "$VENV_PYTHON" ]]; then
    echo "[OK]   .venv present ($("$VENV_PYTHON" --version 2>&1))"
  else
    echo "[WARN] .venv not created yet (run ./start.sh to bootstrap)"
    exit 1
  fi

  if "$VENV_PYTHON" -c "import fb_bot, fb_bot.config, fb_bot.models, fb_bot.db, fb_bot.llm_search, fb_bot.fb_client, fb_bot.telegram_bot, fb_bot.main" 2>/dev/null; then
    echo "[OK]   fb_bot module imports succeeded"
  else
    echo "[FAIL] fb_bot module imports failed"
    exit 1
  fi

  if [[ -f "$SCRIPT_DIR/.env" ]]; then
    echo "[OK]   .env file exists"
  elif [[ -f "$SCRIPT_DIR/.env.example" ]]; then
    echo "[WARN] .env missing (copy .env.example to .env and fill in your Telegram credentials)"
  else
    echo "[WARN] Neither .env nor .env.example found"
  fi

  if playwright_chromium_installed; then
    echo "[OK]   Playwright Chromium browser installed"
  else
    echo "[WARN] Playwright Chromium not installed yet (will install on first ./start.sh or ./start.sh --login)"
  fi

  if command -v ollama >/dev/null 2>&1; then
    if ollama_is_listening; then
      echo "[OK]   Ollama installed and listening on $OLLAMA_HOST_PORT (configured model: $OLLAMA_MODEL)"
    else
      echo "[WARN] Ollama installed but not currently running on $OLLAMA_HOST_PORT"
    fi
  else
    echo "[WARN] Ollama not installed (will install via Homebrew on ./start.sh)"
  fi

  echo "--- Running Python app check ---"
  "$VENV_PYTHON" -m fb_bot.main --check
}

MODE="run"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --check)
      MODE="check"
      shift
      ;;
    --login)
      MODE="login"
      shift
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "$MODE" in
  check)
    run_check
    ;;
  login)
    ensure_venv
    ensure_playwright_chromium
    "$VENV_PYTHON" -m fb_bot.main --login
    ;;
  run)
    load_env_defaults
    ensure_venv
    ensure_playwright_chromium
    ensure_ollama_ready
    if [[ ! -f "$SCRIPT_DIR/.env" ]]; then
      echo "Error: .env file not found. Copy .env.example to .env and set TELEGRAM_BOT_TOKEN and ALLOWED_TELEGRAM_USER_ID." >&2
      exit 1
    fi
    echo "[start.sh] Launching FB-Marketplace-Bot..."
    "$VENV_PYTHON" -m fb_bot.main &
    BOT_PID=$!
    wait "$BOT_PID"
    ;;
esac
