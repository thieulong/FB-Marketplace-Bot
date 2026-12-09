# FB-Marketplace-Bot

A local-first Telegram bot for creating and managing Facebook Marketplace listings—and checking whether a Marketplace listing is a good deal. Send 1–10 item photos (single photo or Telegram album) with optional notes, let a local vision LLM (via Ollama) draft the listing and estimate AUD pricing (with conditional web search when uncertain and a +10% haggling buffer), refine interactively via Telegram buttons, publish directly to Facebook Marketplace via Playwright, monitor incoming Marketplace inquiries with semi-auto replies and daily unsold summaries, and paste any FB Marketplace link to get an instant AU market price & bargain check.

## Prerequisites

- macOS (Apple Silicon / Homebrew recommended) with Python 3.12+
- A Telegram bot token from [@BotFather](https://t.me/BotFather) and your numeric Telegram user ID (e.g. via [@userinfobot](https://t.me/userinfobot))
- [Ollama](https://ollama.com) (automatically installed via Homebrew and started by `./start.sh` if missing)

## Quick Start

### 1. Configure `.env`

Copy the template and fill in your Telegram credentials:

```bash
cp .env.example .env
```

Required variables in `.env`:

- `TELEGRAM_BOT_TOKEN` — Bot token from `@BotFather`
- `ALLOWED_TELEGRAM_USER_ID` — Your numeric Telegram user ID (all other users are strictly ignored)

Optional variables:

- `OLLAMA_MODEL` — Local vision model tag (default: `qwen3.5:35b-a3b`; you can set any Ollama vision model tag)
- `OLLAMA_BASE_URL` — Default `http://127.0.0.1:11435/v1` (isolated port so it won't conflict with another Ollama instance on `11434`)
- `SEARCH_PROVIDER` — `duckduckgo` (default, no API key needed), `tavily`, or `brave`
- `DEFAULT_LOCATION` — Default `Sydney, NSW`
- `PRICE_MARKUP_PCT` — Haggling buffer percentage (default: `10.0`)
- `MESSENGER_POLL_INTERVAL_SEC` — Interval in seconds between Marketplace inbox polls (default: `3600` = 1 hour; missed slots while your Mac is asleep/off are skipped, never queued)
- `RESPONDER_MODE` — Initial inquiry responder mode: `semi_auto` (default), `approval`, or `dry_run`
- `DAILY_SUMMARY_HOUR` — Local hour (0–23) to send the daily unsold listings summary (default: `9`)

### 2. Log into Facebook (One-Time Setup)

Open a visible Chromium window to log into Facebook and complete any 2FA prompts. Your session is persisted in two places so it survives browser restarts cleanly: the Chromium profile directory (`data/fb_profile/`) and a Playwright storage-state backup (`data/fb_storage_state.json`, automatically restored if profile cookies are ever lost):

```bash
./start.sh --login
```

### 3. Start the Bot

```bash
./start.sh
```

`./start.sh` automatically:
1. Creates `.venv` and installs Python dependencies if needed.
2. Installs Playwright Chromium if missing.
3. Ensures Ollama is installed, running on its isolated port (`11435` by default, models stored in `data/ollama_models/`), and has `OLLAMA_MODEL` pulled.
4. Launches the Telegram bot (`python -m fb_bot.main`). Press `Ctrl+C` for a clean shutdown.

To verify your environment without starting the bot:

```bash
./start.sh --check
```

## Telegram Usage

Send 1–10 photos of an item (single photo or album, optionally with a caption such as `"bought last year, tiny scratch on lid"`). The bot replies with a formatted listing preview and interactive buttons:

- **Edit Title / Price / Category / Condition / Description / Location** — Tap a button and send the new value (Condition also provides quick-pick buttons)
- **AI Refine** — Describe changes in natural language (e.g. `"make it punchier and drop price to $80"`)
- **Regenerate** — Re-run vision analysis from the original photos
- **Approve & Publish** — Publishes to Facebook Marketplace headlessly and returns the listing URL (or an error + diagnostic screenshot if Facebook requires attention)
- **Cancel** — Discards the current draft

## Deal Checker (Check Any FB Marketplace Listing)

Thinking of buying something on Facebook Marketplace? Share any listing link directly in your Telegram chat (or run `/deal <url>`) and the bot will:

1. Scrape the listing details (title, asking price, condition, location, description, seller) using your authenticated Playwright session.
2. Search Australian retail (RRP) and secondhand market prices (eBay AU, Gumtree, etc.) via your configured search provider.
3. Reply with a concise deal report including:
   - **Verdict** (`Great Deal`, `Fair Deal`, `Overpriced`, or `Uncertain`)
   - **Original Retail Price (RRP)** and **Typical Secondhand Market Range** in AUD
   - **Suggested Bargain Offer** with a ready-to-copy message you can send to the seller

> Note: Direct link detection only triggers when you are not actively editing a listing draft field or a pending Messenger reply.

## Inquiry Watcher & Responder Modes

While running, the bot polls your Facebook Marketplace inbox every `MESSENGER_POLL_INTERVAL_SEC` seconds (default 5 minutes) and sends a daily unsold summary at `DAILY_SUMMARY_HOUR` (default 9:00 AM) listing active items, days unsold, and inquiry counts.

Switch responder modes live from Telegram with `/mode <mode>`:

| Mode | Behavior |
| --- | --- |
| `semi_auto` *(default)* | Automatically replies to simple availability checks (e.g. *"Is this still available?"*) and notifies you. For offers, questions, or pickup negotiations, sends a Telegram approval card (`Approve & Send`, `Edit Reply`, `Ignore`). |
| `approval` | Never auto-replies. Always sends a Telegram approval card with a suggested reply for you to approve, edit, or ignore. |
| `dry_run` | Logs incoming messages and sends you the suggested reply in Telegram, but never sends messages on Facebook Messenger. |

### Commands

| Command | Description |
| --- | --- |
| `/start` | Welcome message and quick instructions |
| `/help` | List available commands and workflow tips |
| `/status` | Check bot, database, active responder mode, and Facebook session status |
| `/draft` | View and resume your current in-progress listing draft |
| `/listings` | View active listings with days unsold and inquiry counts (auto-syncs from Facebook Marketplace if no local listings exist) |
| `/sync` | Sync your existing active Facebook Marketplace listings into the local database |
| `/chats` | View buyer/item inquiry log and pending reply approvals |
| `/mode [semi_auto\|approval\|dry_run]` | View or switch the live Messenger responder mode |
| `/poll` | Trigger an immediate Marketplace inbox poll |
| `/deal <url>` | Analyze a Facebook Marketplace listing against AU retail & used prices and suggest a bargain offer (you can also just paste a Marketplace link directly) |
| `/sold <id>` | Mark a listing as sold |
| `/cancel` | Cancel the current draft or edit prompt |

## Uninstall

To cleanly remove `.venv/`, `data/` (database, photos, Facebook profile, screenshots), caches, and Playwright browsers without deleting your git source files:

```bash
./uninstall.sh
```

Works safely with `sudo` as well (resolves `$SUDO_USER`'s home directory properly):

```bash
sudo ./uninstall.sh
```

Flags:
- `--yes` / `-y` — Skip confirmation prompts
- `--all` — Also stop Ollama, delete `~/.ollama`, and uninstall Homebrew's `ollama` formula
