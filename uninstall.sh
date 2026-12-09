#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

ASSUME_YES=0
REMOVE_OLLAMA=0

usage() {
  cat <<'EOF'
Usage: [sudo] ./uninstall.sh [OPTIONS]

Safely removes all generated/installed artifacts for FB-Marketplace-Bot while
preserving the repository source files and git history.

Removes:
  - .venv/
  - data/ (SQLite DB, Ollama models, downloaded photos, Facebook profile & cookies, screenshots)
  - .pytest_cache/, __pycache__/, and *.egg-info/
  - Playwright Chromium browser cache (~/Library/Caches/ms-playwright)
  - Optionally: Ollama models (~/.ollama) and Homebrew ollama package

Options:
  --yes, -y   Skip confirmation prompts
  --all       Also stop/remove Ollama models (~/.ollama) and Homebrew ollama package
  --help, -h  Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --yes|-y)
      ASSUME_YES=1
      shift
      ;;
    --all)
      REMOVE_OLLAMA=1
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

# Resolve real user and home directory even when invoked via `sudo ./uninstall.sh`
TARGET_USER="${SUDO_USER:-${USER:-$(id -un)}}"
resolve_home() {
  local user="$1"
  local home_dir=""
  if command -v dscl >/dev/null 2>&1; then
    home_dir="$(dscl . -read "/Users/$user" NFSHomeDirectory 2>/dev/null | awk '{print $2}' || true)"
  fi
  if [[ -z "$home_dir" ]] && command -v getent >/dev/null 2>&1; then
    home_dir="$(getent passwd "$user" 2>/dev/null | cut -d: -f6 || true)"
  fi
  if [[ -z "$home_dir" ]]; then
    home_dir="${HOME:-}"
  fi
  echo "$home_dir"
}

TARGET_HOME="$(resolve_home "$TARGET_USER")"
if [[ -z "$TARGET_HOME" || "$TARGET_HOME" == "/" ]]; then
  echo "Error: Refusing to run with unsafe TARGET_HOME='$TARGET_HOME'." >&2
  exit 1
fi

if [[ -z "$SCRIPT_DIR" || "$SCRIPT_DIR" == "/" ]]; then
  echo "Error: Refusing to run with unsafe SCRIPT_DIR='$SCRIPT_DIR'." >&2
  exit 1
fi

PLAYWRIGHT_CACHE_MAC="$TARGET_HOME/Library/Caches/ms-playwright"
PLAYWRIGHT_CACHE_XDG="$TARGET_HOME/.cache/ms-playwright"
OLLAMA_DIR="$TARGET_HOME/.ollama"

echo "=== FB-Marketplace-Bot Uninstaller ==="
echo "Repository (source files preserved): $SCRIPT_DIR"
echo "Target user / home:                  $TARGET_USER ($TARGET_HOME)"
echo ""
echo "The following project artifacts will be removed:"
echo "  - $SCRIPT_DIR/.venv"
echo "  - $SCRIPT_DIR/data"
echo "  - $SCRIPT_DIR/.pytest_cache"
echo "  - __pycache__ and *.egg-info directories inside $SCRIPT_DIR"
echo "  - $PLAYWRIGHT_CACHE_MAC"
[[ -d "$PLAYWRIGHT_CACHE_XDG" ]] && echo "  - $PLAYWRIGHT_CACHE_XDG"
if [[ "$REMOVE_OLLAMA" -eq 1 ]]; then
  echo "  - $OLLAMA_DIR (Ollama models & data)"
  echo "  - Homebrew 'ollama' package (if installed)"
fi
echo ""

confirm() {
  local prompt="$1"
  if [[ "$ASSUME_YES" -eq 1 ]]; then
    return 0
  fi
  local reply=""
  read -r -p "$prompt [y/N]: " reply
  [[ "$reply" =~ ^[Yy]$ ]]
}

if ! confirm "Proceed with removing FB-Marketplace-Bot runtime artifacts?"; then
  echo "Aborted. Nothing was deleted."
  exit 0
fi

safe_rm_rf() {
  local target="$1"
  if [[ -z "$target" || "$target" == "/" || "$target" == "$TARGET_HOME" || "$target" == "$SCRIPT_DIR" ]]; then
    echo "Refusing unsafe delete of '$target'" >&2
    exit 1
  fi
  if [[ -e "$target" || -L "$target" ]]; then
    echo "[remove] $target"
    rm -rf "$target"
  fi
}

# Stop running bot process and its isolated Ollama listener (without touching other Ollama instances like port 11434)
pkill -f "fb_bot\.main" 2>/dev/null || true
if command -v lsof >/dev/null 2>&1; then
  BOT_OLLAMA_PIDS="$(lsof -tiTCP:11435 -sTCP:LISTEN 2>/dev/null || true)"
  if [[ -n "$BOT_OLLAMA_PIDS" ]]; then
    echo "[stop] Stopping isolated bot Ollama on :11435..."
    kill -TERM $BOT_OLLAMA_PIDS 2>/dev/null || true
  fi
fi
rm -f /tmp/fb_bot_ollama.log 2>/dev/null || true

# Remove local repo artifacts (never touching source files, .git, or .env)
safe_rm_rf "$SCRIPT_DIR/.venv"
safe_rm_rf "$SCRIPT_DIR/data"
safe_rm_rf "$SCRIPT_DIR/.pytest_cache"

find "$SCRIPT_DIR" \
  -path "$SCRIPT_DIR/.git" -prune -o \
  -type d \( -name "__pycache__" -o -name "*.egg-info" \) -print0 |
  while IFS= read -r -d '' dir; do
    safe_rm_rf "$dir"
  done

# Remove Playwright browser caches
safe_rm_rf "$PLAYWRIGHT_CACHE_MAC"
safe_rm_rf "$PLAYWRIGHT_CACHE_XDG"

# Optional Ollama cleanup
DO_OLLAMA="$REMOVE_OLLAMA"
if [[ "$DO_OLLAMA" -eq 0 && "$ASSUME_YES" -eq 0 ]]; then
  echo ""
  if confirm "Also stop Ollama, remove local Ollama models ($OLLAMA_DIR), and uninstall Homebrew 'ollama'?"; then
    DO_OLLAMA=1
  fi
fi

if [[ "$DO_OLLAMA" -eq 1 ]]; then
  echo "[ollama] Stopping Homebrew Ollama processes (leaving any external/custom Ollama binaries untouched)..."
  pkill -f "/opt/homebrew/.*ollama" 2>/dev/null || true

  safe_rm_rf "$OLLAMA_DIR"

  if command -v brew >/dev/null 2>&1 || [[ -x "/opt/homebrew/bin/brew" ]]; then
    BREW_BIN="$(command -v brew 2>/dev/null || echo "/opt/homebrew/bin/brew")"
    if [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
      if sudo -u "$TARGET_USER" "$BREW_BIN" list --formula ollama >/dev/null 2>&1; then
        echo "[ollama] Uninstalling Homebrew ollama package as $TARGET_USER..."
        sudo -u "$TARGET_USER" "$BREW_BIN" uninstall ollama || true
      fi
    else
      if "$BREW_BIN" list --formula ollama >/dev/null 2>&1; then
        echo "[ollama] Uninstalling Homebrew ollama package..."
        "$BREW_BIN" uninstall ollama || true
      fi
    fi
  fi
fi

echo ""
echo "Uninstall complete. Repository source files in $SCRIPT_DIR were preserved."
