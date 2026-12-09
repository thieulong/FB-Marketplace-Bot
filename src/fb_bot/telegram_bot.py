"""Telegram bot interface for FB Marketplace Bot (Phase 1)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import html
import logging
from pathlib import Path
import re
import shutil
from typing import TYPE_CHECKING, Any
import uuid

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from fb_bot.config import Settings
from fb_bot.db import Database
from fb_bot.fb_client import FBMarketplaceClient, FacebookAuthError
from fb_bot.llm_search import VisionPricingService, sync_pickup_location
from fb_bot.messenger_watcher import (
    VALID_MODES,
    build_pending_reply_keyboard,
    format_pending_reply_card,
)
from fb_bot.models import ListingDraft, ListingRecord

if TYPE_CHECKING:
    from fb_bot.messenger_watcher import MessengerWatcher
    from fb_bot.models import DealAnalysis, ScrapedListing

logger = logging.getLogger(__name__)

MAX_PHOTOS = 10
DEFAULT_MEDIA_GROUP_DEBOUNCE_SEC = 1.8

WELCOME_MESSAGE = (
    "Welcome to MeoBoo Facebook Marketplace Bot\n\n"
    "You can start sending 1-10 photos, and I can help you prepare a Marketplace "
    "post for you to review and publish on your Facebook Marketplace profile.\n\n"
    "I can also do more than this, to know more of what I can help with, type /help\n\n"
    "Have fun!"
)

CONDITION_OPTIONS: tuple[str, ...] = (
    "New",
    "Used - Like New",
    "Used - Good",
    "Used - Fair",
)

EDITABLE_FIELDS: dict[str, str] = {
    "title": "Title",
    "price": "Price (whole number in AUD, e.g. 120)",
    "category": "Category",
    "description": "Description",
    "location": "Location (e.g. Sydney, NSW)",
}

FB_MARKETPLACE_URL_RE = re.compile(
    r"https?://(?:"
    r"(?:www\.|m\.|mobile\.|web\.)?(?:facebook\.com|fb\.com)/(?:marketplace/item|share)/[^/?#\s]\S*"
    r"|(?:www\.)?fb\.me/[^/?#\s]\S*"
    r")",
    re.IGNORECASE,
)

VERDICT_BADGES: dict[str, str] = {
    "great_deal": "🟢 Great Deal",
    "great": "🟢 Great Deal",
    "fair_deal": "🟡 Fair Deal",
    "fair": "🟡 Fair Deal",
    "overpriced": "🔴 Overpriced",
    "uncertain": "⚪ Uncertain",
}


@dataclass
class DraftSession:
    """In-memory state for the user's current listing draft."""

    session_id: str
    chat_id: int
    draft: ListingDraft
    pending_action: str | None = None
    preview_message_id: int | None = None


@dataclass
class _MediaGroupBatch:
    """Accumulates photos belonging to a single Telegram media group (album)."""

    session_id: str
    chat_id: int
    reply_message: Message
    photo_paths: list[str] = field(default_factory=list)
    captions: list[str] = field(default_factory=list)
    in_flight: int = 0
    total_seen: int = 0
    task: asyncio.Task[None] | None = None


def build_draft_keyboard() -> InlineKeyboardMarkup:
    """Build the interactive inline keyboard for reviewing a listing draft."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Edit Title", callback_data="edit:title"),
                InlineKeyboardButton("Edit Price", callback_data="edit:price"),
            ],
            [
                InlineKeyboardButton("Edit Category", callback_data="edit:category"),
                InlineKeyboardButton("Edit Condition", callback_data="edit:condition"),
            ],
            [
                InlineKeyboardButton(
                    "Edit Description", callback_data="edit:description"
                ),
                InlineKeyboardButton("Edit Location", callback_data="edit:location"),
            ],
            [
                InlineKeyboardButton("AI Refine", callback_data="action:refine"),
                InlineKeyboardButton("Regenerate", callback_data="action:regenerate"),
            ],
            [
                InlineKeyboardButton(
                    "Approve & Publish", callback_data="action:publish"
                ),
                InlineKeyboardButton("Cancel", callback_data="action:cancel"),
            ],
        ]
    )


def build_condition_keyboard() -> InlineKeyboardMarkup:
    """Build quick-pick condition buttons."""
    rows = [
        [InlineKeyboardButton(opt, callback_data=f"cond:{opt}")]
        for opt in CONDITION_OPTIONS
    ]
    rows.append([InlineKeyboardButton("« Back", callback_data="cond:back")])
    return InlineKeyboardMarkup(rows)


def format_draft_preview(draft: ListingDraft) -> str:
    """Render a clean HTML preview of a ListingDraft."""
    title = html.escape(draft.title)
    category = html.escape(draft.category)
    condition = html.escape(draft.condition)
    location = html.escape(draft.location)
    description = html.escape(draft.description)
    currency = html.escape(draft.currency or "AUD")

    pricing_source = "web search used" if draft.used_web_search else "local estimate"
    price_line = f"<b>Price:</b> ${draft.price} {currency} <i>({pricing_source})</i>"
    if draft.pricing_notes:
        price_line += f"\n<b>Pricing Notes:</b> {html.escape(draft.pricing_notes)}"

    photo_count = len(draft.photo_paths)
    lines = [
        "<b>Listing Draft Preview</b>",
        "",
        f"<b>Title:</b> {title}",
        price_line,
        f"<b>Category:</b> {category}",
        f"<b>Condition:</b> {condition}",
        f"<b>Location:</b> {location}",
        f"<b>Photos:</b> {photo_count}",
        "",
        "<b>Description:</b>",
        description,
    ]
    return "\n".join(lines)


def extract_marketplace_url(text: str) -> str | None:
    """Extract the first Facebook Marketplace item URL from arbitrary text."""
    match = FB_MARKETPLACE_URL_RE.search(text or "")
    if not match:
        return None
    return match.group(0).rstrip(".,)!?]>'\"")


def _format_money_value(value: Any, currency: str) -> str:
    """Format an int/float/string price cleanly with currency."""
    if value is None:
        return "Unknown"
    if isinstance(value, (int, float)):
        return f"${int(round(value)):,} {currency}"
    text = str(value).strip()
    return text or "Unknown"


_PRICE_RANGE_RE = re.compile(
    r"(?:AU\$|A\$|\$)?\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?"
    r"\s*(?:-|–|—|\bto\b)\s*"
    r"(?:AU\$|A\$|\$)?\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?",
    re.IGNORECASE,
)
_CURRENCY_PRICE_RE = re.compile(
    r"(?:AU\$|A\$|\$|AUD\s*)\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?",
    re.IGNORECASE,
)
_LEADING_NUMBER_RE = re.compile(r"^\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?")


def _extract_numeric_price(value: Any) -> float | None:
    """Extract a positive numeric price from an int, float, or price string (range -> midpoint)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    raw = str(value).strip()
    if not raw or "unknown" in raw.lower():
        return None

    def _parse(whole: str, frac: str | None) -> float:
        num_str = whole.replace(",", "")
        if frac:
            num_str = f"{num_str}.{frac}"
        return float(num_str)

    range_match = _PRICE_RANGE_RE.search(raw)
    if range_match:
        low = _parse(range_match.group(1), range_match.group(2))
        high = _parse(range_match.group(3), range_match.group(4))
        if low > 0 and high > 0:
            return (low + high) / 2.0

    curr_match = _CURRENCY_PRICE_RE.search(raw)
    if curr_match:
        val = _parse(curr_match.group(1), curr_match.group(2))
        return val if val > 0 else None

    lead_match = _LEADING_NUMBER_RE.match(raw)
    if lead_match:
        val = _parse(lead_match.group(1), lead_match.group(2))
        return val if val > 0 else None

    return None


def compute_rrp_discount_label(
    asking_price: int | None, original_retail_price: Any
) -> str:
    """Compute a clean '(40% off)' or '(+15% over RRP)' suffix from asking price and RRP."""
    if asking_price is None or asking_price < 0:
        return ""
    if isinstance(original_retail_price, str) and "%" in original_retail_price:
        return ""
    rrp = _extract_numeric_price(original_retail_price)
    if rrp is None or rrp <= 0:
        return ""
    if asking_price > rrp:
        over_pct = max(1, int(round((asking_price / rrp - 1.0) * 100.0)))
        return f"(+{over_pct}% over RRP)"
    off_pct = int(round((1.0 - asking_price / rrp) * 100.0))
    return f"({off_pct}% off)"


def format_deal_analysis(
    analysis: DealAnalysis,
    *,
    scraped: ScrapedListing | None = None,
) -> str:
    """Render a clean, mobile-friendly HTML deal check report."""
    verdict_key = (
        (analysis.verdict or "").strip().lower().replace("-", "_").replace(" ", "_")
    )
    badge = VERDICT_BADGES.get(verdict_key, "⚪ Uncertain")

    currency = html.escape(analysis.currency or "AUD")
    raw_item_name = analysis.item_name or (scraped.title if scraped else "") or "Unknown item"
    item_name = html.escape(raw_item_name)

    effective_asking: int | None = (
        analysis.asking_price
        if analysis.asking_price is not None
        else (scraped.asking_price if scraped is not None else None)
    )
    if effective_asking is not None:
        asking_str = _format_money_value(effective_asking, currency)
    elif scraped is not None and scraped.price_text:
        asking_str = html.escape(scraped.price_text.strip())
    else:
        asking_str = "Not listed"

    rrp_base = _format_money_value(analysis.original_retail_price, currency)
    discount_label = compute_rrp_discount_label(
        effective_asking, analysis.original_retail_price
    )
    rrp_display = f"{rrp_base} {discount_label}".strip() if discount_label else rrp_base
    rrp_str = html.escape(rrp_display)

    used_range_str = (
        html.escape(str(analysis.used_market_range).strip())
        if analysis.used_market_range
        else "Unknown"
    )

    if analysis.suggested_offer is not None:
        offer_str = html.escape(_format_money_value(analysis.suggested_offer, currency))
    else:
        offer_str = "N/A"

    pricing_source = "web search used" if analysis.used_web_search else "local estimate"

    lines = [
        f"<b>{badge}</b>",
        "",
        f"<b>Item:</b> {item_name}",
        f"<b>Asking Price:</b> {asking_str}",
        f"<b>Original Price (RRP):</b> {rrp_str}",
        f"<b>Typical Used Market:</b> {used_range_str}",
        f"<b>Suggested Bargain Offer:</b> {offer_str}",
    ]

    # Short, crisp bullet-style reasoning (max 3 bullets)
    raw_reasoning = analysis.reasoning
    bullet_lines: list[str] = []
    if isinstance(raw_reasoning, str):
        for part in raw_reasoning.splitlines():
            cleaned = part.strip().lstrip("-•*").strip()
            if cleaned:
                bullet_lines.append(f"• {html.escape(cleaned)}")
    elif isinstance(raw_reasoning, (list, tuple)):
        for part in raw_reasoning:
            cleaned = str(part).strip().lstrip("-•*").strip()
            if cleaned:
                bullet_lines.append(f"• {html.escape(cleaned)}")

    if bullet_lines:
        lines.append("")
        lines.append("<b>Reasoning:</b>")
        lines.extend(bullet_lines[:3])

    # Optional Cool Features section (rendered ONLY when non-empty)
    feature_lines: list[str] = []
    for feat in analysis.cool_features or []:
        cleaned = str(feat).strip().lstrip("-•*").strip()
        if cleaned:
            feature_lines.append(f"• {html.escape(cleaned)}")
    if feature_lines:
        lines.append("")
        lines.append("<b>Cool Features:</b>")
        lines.extend(feature_lines[:4])

    # Optional Cheaper Sources section with clickable links (rendered ONLY when non-empty)
    source_lines: list[str] = []
    for src in analysis.cheaper_sources or []:
        if not isinstance(src, dict):
            continue
        src_url = str(src.get("url") or "").strip()
        if not src_url.startswith(("http://", "https://")):
            continue
        src_title = str(src.get("title") or "").strip() or src_url
        src_price = str(src.get("price") or "").strip()
        safe_src_url = html.escape(src_url, quote=True)
        safe_src_title = html.escape(src_title)
        if src_price:
            source_lines.append(
                f'• <a href="{safe_src_url}">{safe_src_title}</a> — {html.escape(src_price)}'
            )
        else:
            source_lines.append(f'• <a href="{safe_src_url}">{safe_src_title}</a>')
    if source_lines:
        lines.append("")
        lines.append("<b>Cheaper Sources:</b>")
        lines.extend(source_lines)

    listing_url = analysis.url or (scraped.url if scraped else "")
    footer_parts = [f"<i>Pricing basis: {pricing_source}</i>"]
    if listing_url:
        safe_url = html.escape(listing_url, quote=True)
        footer_parts.append(f'<a href="{safe_url}">View listing</a>')
    lines.append("")
    lines.append(" · ".join(footer_parts))

    return "\n".join(lines)


def parse_price_input(raw_text: str) -> int | None:
    """Parse a user-provided AUD price string into a non-negative integer."""
    cleaned = raw_text.strip().replace("$", "").replace(",", "")
    cleaned = re.sub(r"\s*(aud|AUD)\s*$", "", cleaned).strip()
    if not cleaned:
        return None
    try:
        value = float(cleaned)
    except ValueError:
        return None
    if value < 0:
        return None
    return int(round(value))


def compute_days_unsold(created_at: str, now: datetime | None = None) -> int:
    """Compute whole days elapsed since a listing's created_at timestamp."""
    if now is None:
        now = datetime.now(timezone.utc)
    try:
        raw = created_at.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = now - dt.astimezone(timezone.utc)
        return max(0, delta.days)
    except Exception:
        return 0


class MarketplaceBot:
    """Single-user Telegram bot for drafting and publishing FB Marketplace listings."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        vision_service: VisionPricingService,
        fb_client: FBMarketplaceClient,
        *,
        watcher: MessengerWatcher | None = None,
        media_group_debounce_sec: float = DEFAULT_MEDIA_GROUP_DEBOUNCE_SEC,
    ) -> None:
        self.settings = settings
        self.db = db
        self.vision_service = vision_service
        self.fb_client = fb_client
        self.watcher = watcher
        self.media_group_debounce_sec = media_group_debounce_sec

        self._active_session: DraftSession | None = None
        self._pending_reply_edit_id: int | None = None
        self._media_groups: dict[str, _MediaGroupBatch] = {}
        self._publish_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Local media cleanup
    # ------------------------------------------------------------------

    def _cleanup_session_photos(
        self,
        photo_paths: list[str],
        *,
        session_id: str | None = None,
    ) -> None:
        """Safely delete downloaded session photos and their session directory."""
        try:
            photos_root = Path(self.settings.photos_dir).resolve()
        except Exception:
            logger.exception("Failed resolving photos_dir for cleanup")
            return

        candidate_dirs: set[Path] = set()
        if session_id:
            try:
                candidate_dirs.add((Path(self.settings.photos_dir) / session_id).resolve())
            except Exception:
                pass

        for raw_path in photo_paths:
            if not raw_path:
                continue
            try:
                file_path = Path(raw_path).resolve()
            except Exception:
                continue
            if not file_path.is_relative_to(photos_root) or file_path == photos_root:
                continue
            try:
                if file_path.is_file() or file_path.is_symlink():
                    file_path.unlink(missing_ok=True)
            except Exception:
                logger.warning("Failed deleting photo file %s", file_path, exc_info=True)
            candidate_dirs.add(file_path.parent)

        for folder in candidate_dirs:
            try:
                resolved_folder = folder.resolve()
                if (
                    resolved_folder != photos_root
                    and resolved_folder.is_relative_to(photos_root)
                    and resolved_folder.is_dir()
                ):
                    shutil.rmtree(resolved_folder, ignore_errors=True)
            except Exception:
                logger.warning("Failed removing photo directory %s", folder, exc_info=True)

    def _cleanup_file(self, path: str | Path | None) -> None:
        """Safely delete a temporary file inside screenshots_dir without raising."""
        if not path:
            return
        try:
            screenshots_root = Path(self.settings.screenshots_dir).resolve()
            file_path = Path(path).resolve()
            if (
                file_path != screenshots_root
                and file_path.is_relative_to(screenshots_root)
                and (file_path.is_file() or file_path.is_symlink())
            ):
                file_path.unlink(missing_ok=True)
        except Exception:
            logger.warning("Failed deleting temporary file %s", path, exc_info=True)

    # ------------------------------------------------------------------
    # Authorization
    # ------------------------------------------------------------------

    def is_authorized(self, update: Update) -> bool:
        """Strictly allow only the configured Telegram user ID."""
        user = update.effective_user
        if user is None:
            return False
        if user.id != self.settings.allowed_telegram_user_id:
            logger.warning(
                "Rejected unauthorized Telegram user_id=%s (username=%s)",
                user.id,
                getattr(user, "username", None),
            )
            return False
        return True

    # ------------------------------------------------------------------
    # Application wiring
    # ------------------------------------------------------------------

    def register_handlers(self, app: Application) -> None:
        """Register all command, photo, callback, and text handlers."""
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("help", self.cmd_help))
        app.add_handler(CommandHandler("status", self.cmd_status))
        app.add_handler(CommandHandler("draft", self.cmd_draft))
        app.add_handler(CommandHandler("listings", self.cmd_listings))
        app.add_handler(CommandHandler("sync", self.cmd_sync))
        app.add_handler(CommandHandler("sold", self.cmd_sold))
        app.add_handler(CommandHandler("cancel", self.cmd_cancel))
        app.add_handler(CommandHandler("mode", self.cmd_mode))
        app.add_handler(CommandHandler("chats", self.cmd_inquiries))
        app.add_handler(CommandHandler("inquiries", self.cmd_inquiries))
        app.add_handler(CommandHandler("poll", self.cmd_poll))
        app.add_handler(CommandHandler("deal", self.cmd_deal))
        app.add_handler(CommandHandler("check", self.cmd_deal))

        app.add_handler(CallbackQueryHandler(self.handle_callback))
        app.add_handler(MessageHandler(filters.PHOTO, self.handle_photo))
        app.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_text)
        )
        app.add_handler(
            MessageHandler(
                filters.COMMAND | (~filters.PHOTO & ~filters.TEXT & ~filters.COMMAND),
                self.handle_unknown,
            )
        )

    def build_application(
        self,
        *,
        post_init: Any = None,
        post_shutdown: Any = None,
    ) -> Application:
        """Create and configure the python-telegram-bot Application."""
        builder = (
            Application.builder()
            .token(self.settings.telegram_bot_token)
            .connect_timeout(30.0)
            .read_timeout(30.0)
            .write_timeout(30.0)
            .pool_timeout(30.0)
            .get_updates_connect_timeout(30.0)
            .get_updates_read_timeout(30.0)
        )
        if post_init is not None:
            builder = builder.post_init(post_init)
        if post_shutdown is not None:
            builder = builder.post_shutdown(post_shutdown)
        app = builder.build()
        self.register_handlers(app)
        return app

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    async def cmd_start(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.message is None:
            return
        await update.message.reply_text(WELCOME_MESSAGE)

    async def cmd_help(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.message is None:
            return
        await update.message.reply_text(
            "Available commands:\n"
            "/start - Welcome & quick instructions\n"
            "/help - Show this help message\n"
            "/status - Show bot, responder mode & Facebook session status\n"
            "/draft - View and resume your current listing draft\n"
            "/listings - Show active listings with days unsold & inquiry counts\n"
            "/sync - Sync your existing Facebook Marketplace listings\n"
            "/sold <id> - Mark a listing as sold\n"
            "/chats - Show buyer inquiries & pending replies\n"
            "/mode [semi_auto|approval|dry_run] - View or change responder mode\n"
            "/poll - Poll Facebook Marketplace Messenger inbox now\n"
            "/deal <fb_marketplace_url> - Check if a Marketplace listing is a good deal (alias: /check)\n"
            "/cancel - Cancel the current draft or pending reply edit\n\n"
            "To create a listing, send 1–10 photos (single or album) with an optional caption.\n"
            "To check a deal, share any Facebook Marketplace listing link directly or use /deal <url>."
        )

    async def cmd_status(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.message is None:
            return

        active_listings = self.db.list_active_listings()
        pending_replies = self.db.list_pending_replies()
        active_mode = (
            self.db.get_setting("responder_mode", self.settings.responder_mode)
            or self.settings.responder_mode
        )
        fb_session_ok = False
        try:
            fb_session_ok = await self.fb_client.check_session()
            fb_status = (
                "Logged in"
                if fb_session_ok
                else "Not logged in (run ./start.sh --login)"
            )
        except Exception as exc:
            logger.exception("Error checking Facebook session")
            fb_status = f"Check failed ({exc})"

        if fb_session_ok and len(active_listings) == 0:
            try:
                items = await self.fb_client.fetch_my_listings()
                self.db.sync_fb_listings(items)
                active_listings = self.db.list_active_listings()
            except Exception:
                logger.warning(
                    "/status auto-sync of active listings failed", exc_info=True
                )

        if fb_session_ok and len(pending_replies) == 0 and self.watcher is not None:
            try:
                await self.watcher.sync_inbox_pending()
                pending_replies = self.db.list_pending_replies()
            except Exception:
                logger.warning(
                    "/status auto-sync of pending replies failed", exc_info=True
                )

        if len(pending_replies) == 0 and fb_session_ok:
            pending_replies_text = "0 (run /poll to check inbox)"
        else:
            pending_replies_text = str(len(pending_replies))

        draft_status = (
            f"In progress ({self._active_session.draft.title}) — use /draft to view"
            if self._active_session is not None
            else "None"
        )

        lines = [
            "Bot Status:",
            f"- Facebook session: {fb_status}",
            f"- Responder mode: {active_mode}",
            f"- Active listings: {len(active_listings)}",
            f"- Pending replies: {pending_replies_text}",
            f"- Current draft: {draft_status}",
            f"- Vision model: {self.settings.ollama_model}",
            f"- Search provider: {self.settings.search_provider}",
            f"- Default location: {self.settings.default_location}",
        ]
        await update.message.reply_text("\n".join(lines))

    async def cmd_draft(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.message is None:
            return

        if self._active_session is None:
            await update.message.reply_text(
                "No active listing draft. Send 1–10 photos to start a new one."
            )
            return

        self._active_session.pending_action = None
        sent = await update.message.reply_text(
            format_draft_preview(self._active_session.draft),
            parse_mode=ParseMode.HTML,
            reply_markup=build_draft_keyboard(),
        )
        self._active_session.preview_message_id = getattr(sent, "message_id", None)

    async def cmd_listings(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.message is None:
            return

        if not self.db.list_active_listings():
            try:
                items = await self.fb_client.fetch_my_listings()
            except FacebookAuthError:
                logger.warning(
                    "/listings auto-sync blocked: Facebook session is not authenticated"
                )
                await update.message.reply_text(
                    "No local active listings found, and Facebook session is not authenticated. "
                    "Run './start.sh --login' to sync your Facebook listings."
                )
                return
            except Exception as exc:
                logger.exception("/listings auto-sync failed")
                await update.message.reply_text(
                    f"No local active listings found, and syncing from Facebook failed: {exc}"
                )
                return

            self.db.sync_fb_listings(items)

        summary = self.db.get_unsold_summary()
        if not summary:
            await update.message.reply_text(
                "No active listings found on Facebook Marketplace."
            )
            return

        lines = [f"<b>Active Listings ({len(summary)}):</b>", ""]
        for item in summary:
            rec_id = item.get("id")
            title = html.escape(str(item.get("title", "")))
            price = item.get("price", 0)
            currency = html.escape(str(item.get("currency") or "AUD"))
            days = int(item.get("days_unsold", 0))
            inquiries = int(item.get("inquiry_count", 0))
            age_label = "Today" if days == 0 else f"{days}d unsold"
            inq_label = f"{inquiries} inquir{'y' if inquiries == 1 else 'ies'}"
            entry = (
                f"<b>#{rec_id}</b> — {title} — ${price} {currency} "
                f"({age_label}, {inq_label})"
            )
            listing_url = item.get("listing_url")
            if listing_url:
                safe_url = html.escape(str(listing_url), quote=True)
                entry += f'\n  <a href="{safe_url}">View listing</a>'
            lines.append(entry)

        await update.message.reply_text(
            "\n".join(lines),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

    async def cmd_sync(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.message is None:
            return

        status_msg = await update.message.reply_text(
            "Syncing your active Facebook Marketplace listings..."
        )
        try:
            items = await self.fb_client.fetch_my_listings()
        except FacebookAuthError:
            logger.warning("Manual /sync blocked: Facebook session is not authenticated")
            await status_msg.edit_text(
                "Facebook session is not authenticated. Run './start.sh --login' to log in."
            )
            return
        except Exception as exc:
            logger.exception("Manual /sync failed")
            await status_msg.edit_text(f"Sync failed: {exc}")
            return

        added, updated = self.db.sync_fb_listings(items)
        await status_msg.edit_text(
            f"Synced {len(items)} listing(s) from Facebook Marketplace "
            f"({added} new, {updated} updated). Use /listings to view them."
        )

    async def cmd_sold(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.message is None:
            return

        args = context.args or []
        if len(args) != 1:
            await update.message.reply_text("Usage: /sold <listing_id>")
            return

        raw_id = args[0].lstrip("#")
        try:
            listing_id = int(raw_id)
        except ValueError:
            await update.message.reply_text(
                f"Invalid listing ID: {args[0]!r}. Usage: /sold <listing_id>"
            )
            return

        updated = self.db.mark_listing_sold(listing_id)
        if updated:
            await update.message.reply_text(f"Listing #{listing_id} marked as sold.")
        else:
            await update.message.reply_text(f"Listing #{listing_id} not found.")

    async def cmd_cancel(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.message is None:
            return

        cancelled_any = False
        if self._active_session is not None:
            old_session = self._active_session
            self._active_session = None
            self._cleanup_session_photos(
                old_session.draft.photo_paths, session_id=old_session.session_id
            )
            cancelled_any = True

        if self._pending_reply_edit_id is not None:
            self._pending_reply_edit_id = None
            cancelled_any = True

        # Cancel any pending media group batches
        for group_id in list(self._media_groups.keys()):
            batch = self._media_groups.pop(group_id)
            if batch.task is not None and not batch.task.done():
                batch.task.cancel()
            self._cleanup_session_photos(
                batch.photo_paths, session_id=batch.session_id
            )
            cancelled_any = True

        if cancelled_any:
            await update.message.reply_text("Current draft/edit cancelled.")
        else:
            await update.message.reply_text("No active draft to cancel.")

    async def cmd_mode(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.message is None:
            return

        args = context.args or []
        current_mode = (
            self.db.get_setting("responder_mode", self.settings.responder_mode)
            or self.settings.responder_mode
        )
        if not args:
            await update.message.reply_text(
                f"Current responder mode: {current_mode}\n"
                f"Usage: /mode [{'|'.join(VALID_MODES)}]"
            )
            return

        requested = args[0].strip().lower()
        if requested not in VALID_MODES:
            await update.message.reply_text(
                f"Invalid mode: {args[0]!r}. Choose one of: {', '.join(VALID_MODES)}"
            )
            return

        self.db.set_setting("responder_mode", requested)
        await update.message.reply_text(f"Responder mode updated to: {requested}")

    async def cmd_inquiries(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.message is None:
            return

        buyers = self.db.list_buyers_and_inquiries()
        pending = self.db.list_pending_replies()

        if len(pending) == 0 and self.watcher is not None:
            try:
                await self.watcher.sync_inbox_pending()
                buyers = self.db.list_buyers_and_inquiries()
                pending = self.db.list_pending_replies()
            except FacebookAuthError:
                logger.warning(
                    "/chats auto-sync skipped: Facebook session is not authenticated"
                )
            except Exception:
                logger.warning(
                    "/chats auto-sync of pending replies failed", exc_info=True
                )

        if not buyers and not pending:
            await update.message.reply_text("No buyer inquiries or pending replies.")
            return

        lines: list[str] = []
        if buyers:
            lines.append(f"<b>Buyer Inquiries ({len(buyers)}):</b>")
            for row in buyers[:20]:
                buyer = html.escape(str(row.get("buyer_name", "Unknown")))
                item = html.escape(str(row.get("listing_title") or "(Unknown item)"))
                msg_count = row.get("message_count", 0)
                last_msg = str(row.get("last_message") or "")
                snippet = (
                    f' — "{html.escape(last_msg[:80])}"' if last_msg else ""
                )
                lines.append(f"- <b>{buyer}</b> on {item} ({msg_count} msg){snippet}")
            lines.append("")

        if pending:
            lines.append(f"<b>Pending Replies ({len(pending)}):</b>")
            for p in pending:
                buyer = html.escape(p.buyer_name)
                item = html.escape(p.listing_title or "(Unknown item)")
                lines.append(
                    f"- <b>#{p.id}</b> {buyer} ({item}): {html.escape(p.buyer_message[:80])}"
                )

        await update.message.reply_text(
            "\n".join(lines).strip(),
            parse_mode=ParseMode.HTML,
        )

    async def cmd_poll(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.message is None:
            return

        if self.watcher is None:
            await update.message.reply_text("Messenger watcher is not configured.")
            return

        status_msg = await update.message.reply_text(
            "Polling Facebook Marketplace inbox..."
        )
        try:
            count = await self.watcher.poll_once()
        except FacebookAuthError:
            logger.warning("Manual /poll blocked: Facebook session is not authenticated")
            await status_msg.edit_text(
                "Facebook session is not authenticated. Run './start.sh --login' to log in."
            )
            return
        except Exception as exc:
            logger.exception("Manual /poll failed")
            await status_msg.edit_text(f"Poll failed: {exc}")
            return

        if count == 0:
            pending_count = len(self.db.list_pending_replies())
            if pending_count > 0:
                await status_msg.edit_text(
                    f"Poll complete. No new messages since last check "
                    f"({pending_count} pending replies awaiting action — use /chats)."
                )
                return

        await status_msg.edit_text(
            f"Poll complete. Processed {count} new message(s)."
        )

    async def cmd_deal(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.message is None:
            return

        raw_args = " ".join(context.args or []).strip()
        url = extract_marketplace_url(raw_args)
        if url is None:
            await update.message.reply_text(
                "Usage: /deal <fb_marketplace_url>\n"
                "Example: /deal https://www.facebook.com/marketplace/item/1234567890/"
            )
            return

        await self._run_deal_check(update.message, url)

    async def _run_deal_check(self, message: Message, url: str) -> None:
        """Scrape a Facebook Marketplace listing and evaluate whether it is a good deal."""
        status_msg = await message.reply_text(
            "Checking this Marketplace listing & AU market prices..."
        )

        try:
            scraped = await self.fb_client.fetch_marketplace_listing(url)
        except Exception as exc:
            logger.exception("FBMarketplaceClient.fetch_marketplace_listing failed")
            await status_msg.edit_text(
                f"Failed to fetch Marketplace listing: {exc}"
            )
            return

        has_title = bool((scraped.title or "").strip())
        has_price = scraped.asking_price is not None or bool(
            (scraped.price_text or "").strip()
        )
        if scraped.error or (not has_title and not has_price):
            err = (scraped.error or "Could not extract title or price from this listing.").strip()
            lower_err = err.lower()
            hint = ""
            if any(
                kw in lower_err
                for kw in ("login", "logged in", "session", "auth", "checkpoint", "cookie")
            ):
                hint = "\n\nPlease re-authenticate Facebook by running: ./start.sh --login"
            await status_msg.edit_text(
                f"Could not check this Marketplace listing: {err}{hint}"
            )
            return

        try:
            analysis = await self.vision_service.evaluate_marketplace_deal(scraped)
        except Exception as exc:
            logger.exception("VisionPricingService.evaluate_marketplace_deal failed")
            await status_msg.edit_text(
                f"Fetched listing, but deal analysis failed: {exc}"
            )
            return

        report_html = format_deal_analysis(analysis, scraped=scraped)
        await status_msg.edit_text(
            report_html,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

    # ------------------------------------------------------------------
    # Photo intake (single + media group album up to 10 photos)
    # ------------------------------------------------------------------

    async def _download_high_res_photo(
        self, message: Message, session_id: str, index: int
    ) -> str:
        """Download the highest-resolution photo from a Telegram message."""
        session_dir = Path(self.settings.photos_dir) / session_id
        session_dir.mkdir(parents=True, exist_ok=True)
        dest_path = session_dir / f"photo_{index:02d}.jpg"

        largest_photo = message.photo[-1]
        tg_file = await largest_photo.get_file()
        await tg_file.download_to_drive(custom_path=str(dest_path))
        return str(dest_path)

    async def handle_photo(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.message is None:
            return

        message = update.message
        if not message.photo:
            return

        media_group_id = message.media_group_id
        if media_group_id:
            await self._handle_media_group_photo(message, media_group_id, context)
            return

        # Single photo upload
        session_id = uuid.uuid4().hex[:12]
        try:
            photo_path = await self._download_high_res_photo(message, session_id, 1)
        except Exception as exc:
            logger.exception("Failed to download photo")
            self._cleanup_session_photos([], session_id=session_id)
            await message.reply_text(f"Failed to download photo: {exc}")
            return

        user_notes = (message.caption or "").strip()
        await self._process_photo_batch(
            session_id=session_id,
            chat_id=message.chat_id,
            reply_message=message,
            photo_paths=[photo_path],
            user_notes=user_notes,
        )

    async def _handle_media_group_photo(
        self,
        message: Message,
        media_group_id: str,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        batch = self._media_groups.get(media_group_id)
        if batch is None:
            batch = _MediaGroupBatch(
                session_id=uuid.uuid4().hex[:12],
                chat_id=message.chat_id,
                reply_message=message,
            )
            self._media_groups[media_group_id] = batch

        if message.caption and message.caption.strip():
            batch.captions.append(message.caption.strip())

        batch.total_seen += 1
        photo_index = batch.total_seen

        # Cancel any scheduled flush while we are still receiving/downloading
        if batch.task is not None and not batch.task.done():
            batch.task.cancel()

        if photo_index <= MAX_PHOTOS:
            batch.in_flight += 1
            try:
                path = await self._download_high_res_photo(
                    message, batch.session_id, photo_index
                )
                batch.photo_paths.append(path)
            except Exception:
                logger.exception(
                    "Failed downloading photo %d in media group %s",
                    photo_index,
                    media_group_id,
                )
            finally:
                batch.in_flight -= 1

        # Reschedule debounce timer (if batch wasn't cancelled)
        if media_group_id in self._media_groups:
            if batch.task is not None and not batch.task.done():
                batch.task.cancel()
            batch.task = asyncio.create_task(
                self._flush_media_group(media_group_id)
            )

    async def _flush_media_group(self, media_group_id: str) -> None:
        try:
            await asyncio.sleep(self.media_group_debounce_sec)
        except asyncio.CancelledError:
            return

        batch = self._media_groups.get(media_group_id)
        if batch is None:
            return
        if batch.in_flight > 0:
            # Wait briefly for any in-flight download to finish
            batch.task = asyncio.create_task(
                self._flush_media_group(media_group_id)
            )
            return

        self._media_groups.pop(media_group_id, None)
        if not batch.photo_paths:
            self._cleanup_session_photos([], session_id=batch.session_id)
            await batch.reply_message.reply_text(
                "Could not download any photos from that album."
            )
            return

        # Keep deterministic ordering by filename
        photo_paths = sorted(batch.photo_paths)[:MAX_PHOTOS]
        user_notes = "\n".join(batch.captions).strip()

        await self._process_photo_batch(
            session_id=batch.session_id,
            chat_id=batch.chat_id,
            reply_message=batch.reply_message,
            photo_paths=photo_paths,
            user_notes=user_notes,
            extra_photos_dropped=max(0, batch.total_seen - MAX_PHOTOS),
        )

    async def _process_photo_batch(
        self,
        *,
        session_id: str,
        chat_id: int,
        reply_message: Message,
        photo_paths: list[str],
        user_notes: str,
        extra_photos_dropped: int = 0,
    ) -> None:
        notice = f"Analyzing {len(photo_paths)} photo(s) and estimating AUD price..."
        if extra_photos_dropped > 0:
            notice += f" (capped at {MAX_PHOTOS} photos; {extra_photos_dropped} extra ignored)"
        status_msg = await reply_message.reply_text(notice)

        try:
            draft = await self.vision_service.generate_draft(
                photo_paths, user_notes=user_notes
            )
        except Exception as exc:
            logger.exception("VisionPricingService.generate_draft failed")
            self._cleanup_session_photos(photo_paths, session_id=session_id)
            await status_msg.edit_text(f"Failed to generate listing draft: {exc}")
            return

        if self._active_session is not None:
            old_session = self._active_session
            self._cleanup_session_photos(
                old_session.draft.photo_paths, session_id=old_session.session_id
            )

        session = DraftSession(
            session_id=session_id,
            chat_id=chat_id,
            draft=draft,
            preview_message_id=getattr(status_msg, "message_id", None),
        )
        self._active_session = session

        await status_msg.edit_text(
            format_draft_preview(draft),
            parse_mode=ParseMode.HTML,
            reply_markup=build_draft_keyboard(),
        )

    # ------------------------------------------------------------------
    # Inline button callbacks
    # ------------------------------------------------------------------

    async def handle_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.callback_query is None:
            return

        query = update.callback_query
        await query.answer()

        data = query.data or ""
        if data.startswith("reply:"):
            await self._handle_pending_reply_callback(query, data)
            return

        session = self._active_session
        if session is None:
            await query.edit_message_text(
                "No active listing draft. Send 1–10 photos to start a new one."
            )
            return

        if data.startswith("edit:"):
            field_name = data.split(":", 1)[1]
            if field_name == "condition":
                session.pending_action = None
                await query.edit_message_reply_markup(
                    reply_markup=build_condition_keyboard()
                )
                return
            if field_name in EDITABLE_FIELDS:
                session.pending_action = f"edit:{field_name}"
                if field_name == "location":
                    prompt_label = f"Location (e.g. {self.settings.default_location})"
                else:
                    prompt_label = EDITABLE_FIELDS[field_name]
                if query.message is not None:
                    await query.message.reply_text(
                        f"Send the new {prompt_label}:"
                    )
                return

        if data.startswith("cond:"):
            choice = data.split(":", 1)[1]
            if choice != "back" and choice in CONDITION_OPTIONS:
                session.draft.condition = choice
                session.pending_action = None
            await query.edit_message_text(
                format_draft_preview(session.draft),
                parse_mode=ParseMode.HTML,
                reply_markup=build_draft_keyboard(),
            )
            return

        if data == "action:refine":
            session.pending_action = "refine"
            if query.message is not None:
                await query.message.reply_text(
                    "Send your AI refinement instruction (e.g. 'Lower price to $90 and mention pickup only'):"
                )
            return

        if data == "action:regenerate":
            session.pending_action = None
            await query.edit_message_text("Regenerating draft from photos...")
            try:
                new_draft = await self.vision_service.generate_draft(
                    session.draft.photo_paths,
                    user_notes=session.draft.user_notes,
                )
                session.draft = new_draft
                await query.edit_message_text(
                    format_draft_preview(session.draft),
                    parse_mode=ParseMode.HTML,
                    reply_markup=build_draft_keyboard(),
                )
            except Exception as exc:
                logger.exception("Regenerate draft failed")
                await query.edit_message_text(
                    f"Failed to regenerate draft: {exc}\n\n"
                    + format_draft_preview(session.draft),
                    parse_mode=ParseMode.HTML,
                    reply_markup=build_draft_keyboard(),
                )
            return

        if data == "action:publish":
            await self._handle_publish(query, session)
            return

        if data == "action:cancel":
            old_session = self._active_session
            self._active_session = None
            if old_session is not None:
                self._cleanup_session_photos(
                    old_session.draft.photo_paths, session_id=old_session.session_id
                )
            await query.edit_message_text("Draft cancelled.")
            return

    async def _handle_pending_reply_callback(self, query: Any, data: str) -> None:
        parts = data.split(":")
        if len(parts) != 3:
            return
        _, action, raw_id = parts
        try:
            reply_id = int(raw_id)
        except ValueError:
            return

        record = self.db.get_pending_reply(reply_id)
        if record is None:
            await query.edit_message_text(f"Pending reply #{reply_id} not found.")
            return

        if action == "ignore":
            self.db.update_pending_reply(reply_id, "ignored")
            if self._pending_reply_edit_id == reply_id:
                self._pending_reply_edit_id = None
            await query.edit_message_text(
                f"Ignored reply #{reply_id} for {html.escape(record.buyer_name)}.",
                parse_mode=ParseMode.HTML,
            )
            return

        if action == "edit":
            self._pending_reply_edit_id = reply_id
            if query.message is not None:
                await query.message.reply_text(
                    f"Send your edited reply for {record.buyer_name} "
                    f"(re: {record.listing_title or 'listing'}):"
                )
            return

        if action == "approve":
            await query.edit_message_text(
                f"Sending reply to {record.buyer_name}..."
            )
            try:
                result = await self.fb_client.send_messenger_reply(
                    record.thread_id, record.suggested_reply
                )
            except Exception as exc:
                logger.exception("send_messenger_reply raised unexpected error")
                card = format_pending_reply_card(
                    reply_id=reply_id,
                    buyer_name=record.buyer_name,
                    listing_title=record.listing_title,
                    buyer_message=record.buyer_message,
                    suggested_reply=record.suggested_reply,
                    error_note=f"Send failed: {exc}",
                )
                await query.edit_message_text(
                    card,
                    parse_mode=ParseMode.HTML,
                    reply_markup=build_pending_reply_keyboard(reply_id),
                )
                return

            if result.success:
                self.db.update_pending_reply(reply_id, "sent")
                self.db.record_message(
                    record.thread_id,
                    record.buyer_name,
                    "outbound",
                    record.suggested_reply,
                    listing_id=record.listing_id,
                    listing_title=record.listing_title,
                )
                if self._pending_reply_edit_id == reply_id:
                    self._pending_reply_edit_id = None
                await query.edit_message_text(
                    f"<b>Reply #{reply_id} sent to {html.escape(record.buyer_name)}:</b>\n"
                    f"{html.escape(record.suggested_reply)}",
                    parse_mode=ParseMode.HTML,
                )
                return

            error_text = result.error or "Unknown send error."
            card = format_pending_reply_card(
                reply_id=reply_id,
                buyer_name=record.buyer_name,
                listing_title=record.listing_title,
                buyer_message=record.buyer_message,
                suggested_reply=record.suggested_reply,
                error_note=f"Send failed: {error_text}",
            )
            await query.edit_message_text(
                card,
                parse_mode=ParseMode.HTML,
                reply_markup=build_pending_reply_keyboard(reply_id),
            )
            if result.screenshot_path:
                screenshot_file = Path(result.screenshot_path)
                try:
                    if query.message is not None and screenshot_file.is_file():
                        with screenshot_file.open("rb") as fh:
                            await query.message.reply_photo(
                                photo=fh,
                                caption=f"Reply failure screenshot: {error_text[:900]}",
                            )
                except Exception:
                    logger.exception("Failed sending reply failure screenshot")
                finally:
                    self._cleanup_file(result.screenshot_path)

    async def _handle_publish(self, query: Any, session: DraftSession) -> None:
        if self._publish_lock.locked():
            if query.message is not None:
                await query.message.reply_text(
                    "A publish operation is already in progress. Please wait."
                )
            return

        async with self._publish_lock:
            session.pending_action = None
            await query.edit_message_text("Publishing to Facebook Marketplace...")

            try:
                result = await self.fb_client.publish_listing(session.draft)
            except Exception as exc:
                logger.exception("Unexpected error during publish_listing")
                error_msg = f"Failed to publish listing: {exc}"
                await query.edit_message_text(
                    f"{html.escape(error_msg)}\n\n"
                    + format_draft_preview(session.draft),
                    parse_mode=ParseMode.HTML,
                    reply_markup=build_draft_keyboard(),
                )
                return

            if result.success:
                listing_id = self.db.create_listing(
                    session.draft, result.listing_url
                )
                self._active_session = None
                self._cleanup_session_photos(
                    session.draft.photo_paths, session_id=session.session_id
                )

                confirm_lines = [
                    "<b>Published to Facebook Marketplace!</b>",
                    f"<b>Listing ID:</b> #{listing_id}",
                    f"<b>Title:</b> {html.escape(session.draft.title)}",
                    f"<b>Price:</b> ${session.draft.price} {html.escape(session.draft.currency or 'AUD')}",
                ]
                if result.listing_url:
                    safe_url = html.escape(result.listing_url, quote=True)
                    confirm_lines.append(
                        f'<b>URL:</b> <a href="{safe_url}">{html.escape(result.listing_url)}</a>'
                    )
                await query.edit_message_text(
                    "\n".join(confirm_lines),
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                return

            # Failure path: report error + screenshot, keep draft available to retry/cancel
            error_text = result.error or "Unknown publishing error."
            await query.edit_message_text(
                f"<b>Publish failed:</b> {html.escape(error_text)}\n\n"
                "Your draft is still saved below — you can edit, retry, or cancel.\n\n"
                + format_draft_preview(session.draft),
                parse_mode=ParseMode.HTML,
                reply_markup=build_draft_keyboard(),
            )

            if result.screenshot_path:
                screenshot_file = Path(result.screenshot_path)
                try:
                    if query.message is not None and screenshot_file.is_file():
                        with screenshot_file.open("rb") as fh:
                            await query.message.reply_photo(
                                photo=fh,
                                caption=f"Publish failure screenshot: {error_text[:900]}",
                            )
                except Exception:
                    logger.exception(
                        "Failed sending failure screenshot %s",
                        screenshot_file,
                    )
                finally:
                    self._cleanup_file(result.screenshot_path)

    # ------------------------------------------------------------------
    # Text input (field edits & AI refine)
    # ------------------------------------------------------------------

    async def handle_text(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.message is None:
            return

        text = (update.message.text or "").strip()
        if not text:
            return

        if self._pending_reply_edit_id is not None:
            reply_id = self._pending_reply_edit_id
            self._pending_reply_edit_id = None
            record = self.db.get_pending_reply(reply_id)
            if record is None:
                await update.message.reply_text(
                    f"Pending reply #{reply_id} no longer exists."
                )
                return

            status_msg = await update.message.reply_text(
                f"Sending edited reply to {record.buyer_name}..."
            )
            try:
                result = await self.fb_client.send_messenger_reply(
                    record.thread_id, text
                )
            except Exception as exc:
                logger.exception("Failed sending edited reply #%s", reply_id)
                self.db.update_pending_reply(reply_id, "pending", suggested_reply=text)
                await status_msg.edit_text(
                    f"Failed to send edited reply: {exc}",
                    reply_markup=build_pending_reply_keyboard(reply_id),
                )
                return

            if result.success:
                self.db.update_pending_reply(reply_id, "sent", suggested_reply=text)
                self.db.record_message(
                    record.thread_id,
                    record.buyer_name,
                    "outbound",
                    text,
                    listing_id=record.listing_id,
                    listing_title=record.listing_title,
                )
                await status_msg.edit_text(
                    f"<b>Edited reply #{reply_id} sent to {html.escape(record.buyer_name)}:</b>\n"
                    f"{html.escape(text)}",
                    parse_mode=ParseMode.HTML,
                )
            else:
                error_text = result.error or "Unknown send error."
                self.db.update_pending_reply(reply_id, "pending", suggested_reply=text)
                card = format_pending_reply_card(
                    reply_id=reply_id,
                    buyer_name=record.buyer_name,
                    listing_title=record.listing_title,
                    buyer_message=record.buyer_message,
                    suggested_reply=text,
                    error_note=f"Send failed: {error_text}",
                )
                await status_msg.edit_text(
                    card,
                    parse_mode=ParseMode.HTML,
                    reply_markup=build_pending_reply_keyboard(reply_id),
                )
                if result.screenshot_path:
                    screenshot_file = Path(result.screenshot_path)
                    try:
                        if screenshot_file.is_file():
                            with screenshot_file.open("rb") as fh:
                                await update.message.reply_photo(
                                    photo=fh,
                                    caption=f"Reply failure screenshot: {error_text[:900]}",
                                )
                    except Exception:
                        logger.exception("Failed sending edited reply failure screenshot")
                    finally:
                        self._cleanup_file(result.screenshot_path)
            return

        session = self._active_session
        if session is None or session.pending_action is None:
            marketplace_url = extract_marketplace_url(text)
            if marketplace_url is not None:
                await self._run_deal_check(update.message, marketplace_url)
                return
            await update.message.reply_text(WELCOME_MESSAGE)
            return

        action = session.pending_action

        if action == "refine":
            status_msg = await update.message.reply_text("Refining draft with AI...")
            try:
                refined = await self.vision_service.refine_draft(
                    session.draft, text
                )
                session.draft = refined
                session.pending_action = None
                await status_msg.edit_text(
                    format_draft_preview(session.draft),
                    parse_mode=ParseMode.HTML,
                    reply_markup=build_draft_keyboard(),
                )
            except Exception as exc:
                logger.exception("VisionPricingService.refine_draft failed")
                await status_msg.edit_text(
                    f"AI refinement failed: {exc}\nTry sending another instruction or tap Cancel."
                )
            return

        if action.startswith("edit:"):
            field_name = action.split(":", 1)[1]
            if field_name == "price":
                parsed = parse_price_input(text)
                if parsed is None:
                    await update.message.reply_text(
                        "Please enter a valid whole-number price in AUD (e.g. 120)."
                    )
                    return
                session.draft.price = parsed
            elif field_name == "title":
                session.draft.title = text
            elif field_name == "category":
                session.draft.category = text
            elif field_name == "description":
                session.draft.description = text
            elif field_name == "location":
                session.draft.location = text
                session.draft.description = sync_pickup_location(
                    session.draft.description, text
                )
            else:
                session.pending_action = None
                return

            session.pending_action = None
            await update.message.reply_text(
                format_draft_preview(session.draft),
                parse_mode=ParseMode.HTML,
                reply_markup=build_draft_keyboard(),
            )

    async def handle_unknown(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self.is_authorized(update) or update.message is None:
            return
        await update.message.reply_text(WELCOME_MESSAGE)
