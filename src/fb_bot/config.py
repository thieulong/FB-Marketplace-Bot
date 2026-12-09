"""Application configuration loaded from environment variables / .env."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, field_validator

VALID_SEARCH_PROVIDERS = {"duckduckgo", "tavily", "brave"}
VALID_RESPONDER_MODES = {"semi_auto", "approval", "dry_run"}


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value: {value!r}")


def _optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


class Settings(BaseModel):
    """Central configuration contract for FB-Marketplace-Bot."""

    telegram_bot_token: str
    allowed_telegram_user_id: int

    ollama_base_url: str = "http://127.0.0.1:11435/v1"
    ollama_model: str = "qwen3.5:35b-a3b"

    search_provider: str = "duckduckgo"
    tavily_api_key: str | None = None
    brave_api_key: str | None = None

    currency: str = "AUD"
    price_markup_pct: float = 10.0
    default_location: str = "Sydney, NSW"

    data_dir: Path = Path("data")
    db_path: Path = Path("data/bot.db")
    fb_profile_dir: Path = Path("data/fb_profile")
    photos_dir: Path = Path("data/photos")
    screenshots_dir: Path = Path("data/screenshots")

    fb_headless: bool = True
    messenger_poll_interval_sec: int = 3600
    responder_mode: str = "semi_auto"
    daily_summary_hour: int = 9

    @field_validator("search_provider")
    @classmethod
    def _validate_search_provider(cls, v: str) -> str:
        normalized = v.strip().lower()
        if normalized not in VALID_SEARCH_PROVIDERS:
            raise ValueError(
                f"search_provider must be one of {sorted(VALID_SEARCH_PROVIDERS)}, got {v!r}"
            )
        return normalized

    @field_validator("responder_mode")
    @classmethod
    def _validate_responder_mode(cls, v: str) -> str:
        normalized = v.strip().lower()
        if normalized not in VALID_RESPONDER_MODES:
            raise ValueError(
                f"responder_mode must be one of {sorted(VALID_RESPONDER_MODES)}, got {v!r}"
            )
        return normalized

    @field_validator("daily_summary_hour")
    @classmethod
    def _validate_daily_summary_hour(cls, v: int) -> int:
        if not 0 <= v <= 23:
            raise ValueError(f"daily_summary_hour must be between 0 and 23, got {v}")
        return v

    def ensure_directories(self) -> None:
        """Create required local runtime directories if they do not exist."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.fb_profile_dir.mkdir(parents=True, exist_ok=True)
        self.photos_dir.mkdir(parents=True, exist_ok=True)
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_env(cls, env_file: str | Path | None = None) -> "Settings":
        """Load Settings from environment variables (and optional .env file)."""
        if env_file is not None:
            load_dotenv(dotenv_path=env_file, override=False)
        else:
            load_dotenv(override=False)

        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise ValueError("TELEGRAM_BOT_TOKEN is required")

        raw_user_id = os.getenv("ALLOWED_TELEGRAM_USER_ID", "").strip()
        if not raw_user_id:
            raise ValueError("ALLOWED_TELEGRAM_USER_ID is required")
        try:
            allowed_user_id = int(raw_user_id)
        except ValueError as exc:
            raise ValueError(
                f"ALLOWED_TELEGRAM_USER_ID must be an integer, got {raw_user_id!r}"
            ) from exc

        data_dir = Path(os.getenv("DATA_DIR", "data").strip() or "data")

        def _path_env(env_key: str, default_subpath: str) -> Path:
            raw = os.getenv(env_key, "").strip()
            return Path(raw) if raw else data_dir / default_subpath

        return cls(
            telegram_bot_token=token,
            allowed_telegram_user_id=allowed_user_id,
            ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11435/v1").strip(),
            ollama_model=os.getenv("OLLAMA_MODEL", "qwen3.5:35b-a3b").strip(),
            search_provider=os.getenv("SEARCH_PROVIDER", "duckduckgo").strip(),
            tavily_api_key=_optional_str(os.getenv("TAVILY_API_KEY")),
            brave_api_key=_optional_str(os.getenv("BRAVE_API_KEY")),
            currency=os.getenv("CURRENCY", "AUD").strip() or "AUD",
            price_markup_pct=float(os.getenv("PRICE_MARKUP_PCT", "10.0")),
            default_location=os.getenv("DEFAULT_LOCATION", "Sydney, NSW").strip() or "Sydney, NSW",
            data_dir=data_dir,
            db_path=_path_env("DB_PATH", "bot.db"),
            fb_profile_dir=_path_env("FB_PROFILE_DIR", "fb_profile"),
            photos_dir=_path_env("PHOTOS_DIR", "photos"),
            screenshots_dir=_path_env("SCREENSHOTS_DIR", "screenshots"),
            fb_headless=_parse_bool(os.getenv("FB_HEADLESS"), True),
            messenger_poll_interval_sec=int(os.getenv("MESSENGER_POLL_INTERVAL_SEC", "3600")),
            responder_mode=os.getenv("RESPONDER_MODE", "semi_auto").strip() or "semi_auto",
            daily_summary_hour=int(os.getenv("DAILY_SUMMARY_HOUR", "9")),
        )
