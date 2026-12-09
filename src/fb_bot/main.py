"""CLI entrypoint and application lifecycle for FB Marketplace Bot."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
import logging
import os
from pathlib import Path
import sys
import tempfile

from telegram.ext import Application

from fb_bot.config import Settings
from fb_bot.db import Database
from fb_bot.fb_client import FBMarketplaceClient
from fb_bot.llm_search import VisionPricingService
from fb_bot.messenger_watcher import MessengerWatcher
from fb_bot.telegram_bot import MarketplaceBot

logger = logging.getLogger(__name__)


def configure_logging(level: str = "INFO") -> None:
    """Configure root logging for CLI and bot runtime."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    # Silence httpx/httpcore INFO logs so Telegram bot token URLs are never printed
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fb-bot",
        description="Facebook Marketplace local vision + Telegram listing bot.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate imports, settings structure, and database initialization, then exit.",
    )
    parser.add_argument(
        "--dry-check",
        action="store_true",
        help="Same as --check without requiring live Telegram credentials in .env.",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Launch interactive Chromium window to log into Facebook Marketplace.",
    )
    parser.add_argument(
        "--log-level",
        default=os.getenv("LOG_LEVEL", "INFO"),
        help="Logging level (DEBUG, INFO, WARNING, ERROR).",
    )
    return parser


def run_check(*, dry_check: bool = False) -> int:
    """Validate core imports, settings structure, and SQLite DB initialization."""
    print("FB-Marketplace-Bot self-check:")

    # 1. Verify core symbols are importable
    from fb_bot import (  # noqa: F401
        config,
        db,
        fb_client,
        llm_search,
        messenger_watcher,
        models,
        telegram_bot,
    )

    print("  [OK] Core module imports")

    # 2. Check Settings loading / .env presence
    env_loaded = False
    settings: Settings | None = None
    try:
        settings = Settings.from_env()
        env_loaded = True
        print(
            f"  [OK] Settings loaded (model={settings.ollama_model}, "
            f"search={settings.search_provider}, location={settings.default_location})"
        )
    except Exception as exc:
        if dry_check:
            print(f"  [WARN] Live .env not configured ({exc}) — continuing dry-check")
        else:
            print(
                f"  [WARN] .env incomplete or missing ({exc}) — copy .env.example to .env before running the bot"
            )

    # 3. Verify SQLite DB initialization (use real db_path if configured, else temp DB)
    try:
        if env_loaded and settings is not None:
            database = Database(settings.db_path)
            database.init_db()
            print(f"  [OK] SQLite DB initialized at {settings.db_path}")
        else:
            with tempfile.TemporaryDirectory(prefix="fb_bot_check_") as tmp_dir:
                temp_db = Path(tmp_dir) / "check.db"
                database = Database(temp_db)
                database.init_db()
                print("  [OK] SQLite DB schema verified (temp DB)")
    except Exception as exc:
        print(f"  [FAIL] SQLite DB init failed: {exc}", file=sys.stderr)
        return 1

    print("Core checks passed.")
    return 0


def _load_settings_for_login() -> Settings:
    """Load Settings for --login, falling back to safe defaults if Telegram env vars are unset."""
    try:
        return Settings.from_env()
    except Exception:
        data_dir = Path(os.getenv("DATA_DIR", "data"))
        return Settings(
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "login-only"),
            allowed_telegram_user_id=int(
                os.getenv("ALLOWED_TELEGRAM_USER_ID", "0") or "0"
            ),
            data_dir=data_dir,
            db_path=Path(os.getenv("DB_PATH", str(data_dir / "bot.db"))),
            fb_profile_dir=Path(
                os.getenv("FB_PROFILE_DIR", str(data_dir / "fb_profile"))
            ),
            photos_dir=Path(os.getenv("PHOTOS_DIR", str(data_dir / "photos"))),
            screenshots_dir=Path(
                os.getenv("SCREENSHOTS_DIR", str(data_dir / "screenshots"))
            ),
            fb_headless=False,
        )


async def run_login() -> int:
    """Run interactive Facebook Marketplace login via Playwright."""
    settings = _load_settings_for_login()
    client = FBMarketplaceClient(settings)
    try:
        logged_in = await client.login_interactive()
        if logged_in:
            print("Facebook login succeeded and session was saved.")
            return 0
        print("Facebook login did not complete.", file=sys.stderr)
        return 1
    finally:
        await client.close()


class BotRuntime:
    """Coordinates bot services, Telegram application, and Messenger watcher."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db = Database(settings.db_path)
        self.vision_service = VisionPricingService(settings)
        self.fb_client = FBMarketplaceClient(settings)
        self._app: Application | None = None
        self.watcher = MessengerWatcher(
            settings=settings,
            db=self.db,
            vision_service=self.vision_service,
            fb_client=self.fb_client,
            notify_callback=self._notify_owner,
        )
        self.bot = MarketplaceBot(
            settings=settings,
            db=self.db,
            vision_service=self.vision_service,
            fb_client=self.fb_client,
            watcher=self.watcher,
        )
        self._background_tasks: list[asyncio.Task[None]] = []

    async def _notify_owner(
        self,
        text: str,
        *,
        reply_markup=None,
        parse_mode: str | None = None,
    ) -> None:
        """Send a proactive notification to the authorized Telegram owner."""
        if self._app is None:
            logger.warning("Cannot notify owner before Telegram app is initialized.")
            return
        await self._app.bot.send_message(
            chat_id=self.settings.allowed_telegram_user_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )

    async def _post_init(self, app: Application) -> None:
        """Called once Telegram Application initializes; starts MessengerWatcher."""
        self._app = app
        logger.info(
            "Bot initialized (model=%s, search=%s, allowed_user=%s, mode=%s)",
            self.settings.ollama_model,
            self.settings.search_provider,
            self.settings.allowed_telegram_user_id,
            self.watcher.get_mode(),
        )
        watcher_task = asyncio.create_task(
            self.watcher.run_forever(), name="messenger_watcher"
        )
        self._background_tasks.append(watcher_task)

    async def _post_shutdown(self, app: Application) -> None:
        """Gracefully cancel background tasks and close Playwright resources."""
        for task in self._background_tasks:
            if not task.done():
                task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
            self._background_tasks.clear()

        logger.info("Closing Facebook Marketplace browser client...")
        await self.fb_client.close()
        logger.info("Shutdown complete.")

    def run(self) -> None:
        """Initialize storage and start polling Telegram updates."""
        self.db.init_db()
        app = self.bot.build_application(
            post_init=self._post_init,
            post_shutdown=self._post_shutdown,
        )
        logger.info("Starting Telegram bot polling...")
        app.run_polling(drop_pending_updates=False, bootstrap_retries=-1)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.log_level)

    if args.check or args.dry_check:
        return run_check(dry_check=args.dry_check)

    if args.login:
        return asyncio.run(run_login())

    try:
        settings = Settings.from_env()
    except Exception as exc:
        print(
            f"Configuration error: {exc}\n"
            "Ensure .env exists with TELEGRAM_BOT_TOKEN and ALLOWED_TELEGRAM_USER_ID.",
            file=sys.stderr,
        )
        return 1

    runtime = BotRuntime(settings)
    runtime.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
