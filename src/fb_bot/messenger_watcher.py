"""Background Messenger watcher and daily unsold summary scheduler (Phase 2)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
import html
import logging
import re
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode

from fb_bot.config import Settings
from fb_bot.db import Database
from fb_bot.fb_client import FBMarketplaceClient, FacebookAuthError
from fb_bot.llm_search import VisionPricingService
from fb_bot.models import IncomingMessage, ReplyClassification, ResponderMode

logger = logging.getLogger(__name__)

VALID_MODES: tuple[str, ...] = (
    ResponderMode.SEMI_AUTO.value,
    ResponderMode.APPROVAL.value,
    ResponderMode.DRY_RUN.value,
)

NotifyCallback = Callable[..., Awaitable[Any]]

_SIMPLE_AVAILABILITY_RE = re.compile(
    r"\b(?:is\s+(?:this|it)\s+)?(?:still\s+)?available\b",
    re.IGNORECASE,
)


def _is_simple_availability_text(text: str) -> bool:
    """Fast regex check for simple Marketplace availability inquiries."""
    return bool(_SIMPLE_AVAILABILITY_RE.search(text or ""))


def build_pending_reply_keyboard(reply_id: int) -> InlineKeyboardMarkup:
    """Build Approve & Send / Edit Reply / Ignore inline buttons for a pending reply."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Approve & Send", callback_data=f"reply:approve:{reply_id}"
                ),
                InlineKeyboardButton(
                    "Edit Reply", callback_data=f"reply:edit:{reply_id}"
                ),
            ],
            [
                InlineKeyboardButton(
                    "Ignore", callback_data=f"reply:ignore:{reply_id}"
                ),
            ],
        ]
    )


def format_pending_reply_card(
    *,
    reply_id: int,
    buyer_name: str,
    listing_title: str,
    buyer_message: str,
    suggested_reply: str,
    intent: str = "",
    error_note: str = "",
) -> str:
    """Format an HTML Telegram approval card for a buyer inquiry."""
    lines = [
        f"<b>Buyer Inquiry #{reply_id}</b>",
        f"<b>Buyer:</b> {html.escape(buyer_name)}",
        f"<b>Item:</b> {html.escape(listing_title or '(Unknown item)')}",
    ]
    if intent:
        lines.append(f"<b>Intent:</b> {html.escape(intent)}")
    lines.extend(
        [
            "",
            f"<b>Message:</b>\n{html.escape(buyer_message)}",
            "",
            f"<b>Suggested Reply:</b>\n{html.escape(suggested_reply)}",
        ]
    )
    if error_note:
        lines.extend(["", f"<b>Note:</b> {html.escape(error_note)}"])
    return "\n".join(lines)


class MessengerWatcher:
    """Polls Facebook Marketplace Messenger inbox and dispatches replies/approvals."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        vision_service: VisionPricingService,
        fb_client: FBMarketplaceClient,
        notify_callback: NotifyCallback,
    ) -> None:
        self.settings = settings
        self.db = db
        self.vision_service = vision_service
        self.fb_client = fb_client
        self.notify_callback = notify_callback

    def get_mode(self) -> str:
        """Read the live responder mode from DB settings with config fallback."""
        mode = self.db.get_setting("responder_mode", self.settings.responder_mode)
        if mode in VALID_MODES:
            return str(mode)
        return ResponderMode.SEMI_AUTO.value

    def _build_instant_draft(self, msg: IncomingMessage) -> str:
        """Build a fast, polite draft reply without calling the LLM."""
        if _is_simple_availability_text(msg.message_text):
            return (
                f"Hi {msg.buyer_name}, yes it's still available! "
                f"Pickup is at {self.settings.default_location}. "
                "Cash or PayID both work."
            )
        return (
            f"Hi {msg.buyer_name}, thanks for your message! "
            "Let me get back to you shortly."
        )

    async def sync_inbox_pending(self) -> int:
        """Fast, read-only inbox sync that queues unanswered buyer threads as pending replies.

        Never auto-sends Messenger replies and never blocks on slow LLM calls.
        """
        messages: list[IncomingMessage] = (
            await self.fb_client.poll_marketplace_messages()
        )
        if not messages:
            return 0

        existing_pending = {
            (p.thread_id, p.buyer_message)
            for p in self.db.list_pending_replies()
        }
        added = 0

        for msg in messages:
            listing = (
                self.db.find_listing_by_title(msg.listing_title)
                if msg.listing_title
                else None
            )
            listing_id = listing.id if listing is not None else None

            self.db.upsert_buyer(
                msg.thread_id,
                msg.buyer_name,
                listing_id=listing_id,
                listing_title=msg.listing_title,
            )
            self.db.record_message(
                msg.thread_id,
                msg.buyer_name,
                "inbound",
                msg.message_text,
                external_id=msg.message_id,
                listing_id=listing_id,
                listing_title=msg.listing_title,
            )

            key = (msg.thread_id, msg.message_text)
            if key not in existing_pending:
                suggested_reply = self._build_instant_draft(msg)
                self.db.create_pending_reply(
                    msg.thread_id,
                    msg.buyer_name,
                    listing_id,
                    msg.listing_title,
                    msg.message_text,
                    suggested_reply,
                )
                existing_pending.add(key)
                added += 1

        return added

    async def poll_once(self, *, classify_timeout_sec: float = 45.0) -> int:
        """Poll Marketplace inbox once and process all new non-duplicate messages."""
        messages: list[IncomingMessage] = (
            await self.fb_client.poll_marketplace_messages()
        )
        if not messages:
            return 0

        mode = self.get_mode()
        processed = 0

        for msg in messages:
            listing = (
                self.db.find_listing_by_title(msg.listing_title)
                if msg.listing_title
                else None
            )
            listing_id = listing.id if listing is not None else None

            self.db.upsert_buyer(
                msg.thread_id,
                msg.buyer_name,
                listing_id=listing_id,
                listing_title=msg.listing_title,
            )
            is_new = self.db.record_message(
                msg.thread_id,
                msg.buyer_name,
                "inbound",
                msg.message_text,
                external_id=msg.message_id,
                listing_id=listing_id,
                listing_title=msg.listing_title,
            )
            if not is_new:
                continue

            processed += 1
            try:
                classification = await asyncio.wait_for(
                    self.vision_service.classify_and_draft_reply(msg, listing),
                    timeout=classify_timeout_sec,
                )
            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError, Exception) as exc:
                logger.warning(
                    "classify_and_draft_reply failed/timed out for thread %s (%s); using fallback draft",
                    msg.thread_id,
                    exc or type(exc).__name__,
                )
                classification = ReplyClassification(
                    intent="other",
                    is_simple_availability=False,
                    suggested_reply=self._build_instant_draft(msg),
                    confidence=0.0,
                )

            await self._handle_classified_message(
                msg=msg,
                listing_id=listing_id,
                mode=mode,
                intent=classification.intent,
                is_simple_availability=classification.is_simple_availability,
                suggested_reply=classification.suggested_reply,
            )

        return processed

    async def _handle_classified_message(
        self,
        *,
        msg: IncomingMessage,
        listing_id: int | None,
        mode: str,
        intent: str,
        is_simple_availability: bool,
        suggested_reply: str,
    ) -> None:
        if mode == ResponderMode.DRY_RUN.value:
            text = (
                "<b>[DRY RUN] New Buyer Inquiry</b>\n"
                f"<b>Buyer:</b> {html.escape(msg.buyer_name)}\n"
                f"<b>Item:</b> {html.escape(msg.listing_title or '(Unknown item)')}\n"
                f"<b>Intent:</b> {html.escape(intent)}\n\n"
                f"<b>Message:</b>\n{html.escape(msg.message_text)}\n\n"
                f"<b>Suggested Reply (not sent):</b>\n{html.escape(suggested_reply)}"
            )
            await self.notify_callback(
                text, reply_markup=None, parse_mode=ParseMode.HTML
            )
            return

        if mode == ResponderMode.SEMI_AUTO.value and is_simple_availability:
            result = await self.fb_client.send_messenger_reply(
                msg.thread_id, suggested_reply
            )
            if result.success:
                self.db.record_message(
                    msg.thread_id,
                    msg.buyer_name,
                    "outbound",
                    suggested_reply,
                    listing_id=listing_id,
                    listing_title=msg.listing_title,
                )
                text = (
                    "<b>Auto-Replied (Semi-Auto)</b>\n"
                    f"<b>Buyer:</b> {html.escape(msg.buyer_name)}\n"
                    f"<b>Item:</b> {html.escape(msg.listing_title or '(Unknown item)')}\n\n"
                    f"<b>Message:</b>\n{html.escape(msg.message_text)}\n\n"
                    f"<b>Sent Reply:</b>\n{html.escape(suggested_reply)}"
                )
                await self.notify_callback(
                    text, reply_markup=None, parse_mode=ParseMode.HTML
                )
                return

            # Auto-send failed: queue as pending reply so owner can retry/edit/ignore
            reply_id = self.db.create_pending_reply(
                msg.thread_id,
                msg.buyer_name,
                listing_id,
                msg.listing_title,
                msg.message_text,
                suggested_reply,
            )
            card = format_pending_reply_card(
                reply_id=reply_id,
                buyer_name=msg.buyer_name,
                listing_title=msg.listing_title,
                buyer_message=msg.message_text,
                suggested_reply=suggested_reply,
                intent=intent,
                error_note=f"Auto-reply failed ({result.error or 'unknown error'}). You can retry below.",
            )
            await self.notify_callback(
                card,
                reply_markup=build_pending_reply_keyboard(reply_id),
                parse_mode=ParseMode.HTML,
            )
            return

        # Approval mode OR non-simple inquiry in semi_auto mode
        reply_id = self.db.create_pending_reply(
            msg.thread_id,
            msg.buyer_name,
            listing_id,
            msg.listing_title,
            msg.message_text,
            suggested_reply,
        )
        card = format_pending_reply_card(
            reply_id=reply_id,
            buyer_name=msg.buyer_name,
            listing_title=msg.listing_title,
            buyer_message=msg.message_text,
            suggested_reply=suggested_reply,
            intent=intent,
        )
        await self.notify_callback(
            card,
            reply_markup=build_pending_reply_keyboard(reply_id),
            parse_mode=ParseMode.HTML,
        )

    async def maybe_send_daily_summary(
        self, now: datetime | None = None
    ) -> bool:
        """Send a once-per-day unsold listings & inquiries summary during daily_summary_hour.

        If the Mac was asleep/off during that hour, the missed summary is skipped
        rather than queued or sent late.
        """
        current = now or datetime.now()
        if current.hour != self.settings.daily_summary_hour:
            return False

        today_str = current.date().isoformat()
        last_sent = self.db.get_setting("last_daily_summary_date")
        if last_sent == today_str:
            return False

        summary = self.db.get_unsold_summary()
        pending = self.db.list_pending_replies()
        if not summary and not pending:
            self.db.set_setting("last_daily_summary_date", today_str)
            return False

        lines = [f"<b>Daily Unsold Summary ({today_str})</b>", ""]
        if summary:
            for item in summary:
                listing_id = item.get("id")
                title = html.escape(str(item.get("title", "")))
                price = item.get("price", 0)
                currency = html.escape(str(item.get("currency", "AUD")))
                days = int(item.get("days_unsold", 0))
                inquiries = int(item.get("inquiry_count", 0))
                age = "Today" if days == 0 else f"{days}d unsold"
                lines.append(
                    f"<b>#{listing_id}</b> — {title} — ${price} {currency} "
                    f"({age}, {inquiries} inquir{'y' if inquiries == 1 else 'ies'})"
                )
        else:
            lines.append("No active unsold listings.")

        if pending:
            lines.extend(
                [
                    "",
                    f"<b>Pending replies awaiting approval:</b> {len(pending)} (use /chats)",
                ]
            )

        await self.notify_callback(
            "\n".join(lines), reply_markup=None, parse_mode=ParseMode.HTML
        )
        self.db.set_setting("last_daily_summary_date", today_str)
        return True

    @staticmethod
    def _seconds_until_next_slot(
        interval: int, now: datetime | None = None
    ) -> float:
        """Compute delay until the next wall-clock interval boundary (no catch-up)."""
        current = now or datetime.now()
        epoch_sec = current.timestamp()
        remainder = epoch_sec % interval
        delay = interval - remainder
        # Avoid tight-looping if we land right on a boundary
        if delay < 1.0:
            delay += interval
        return delay

    async def _maybe_notify_auth_error(
        self, error_detail: str, now: datetime | None = None
    ) -> bool:
        """Notify the owner at most once per day when Facebook auth has expired."""
        current = now or datetime.now()
        today_str = current.date().isoformat()
        last_sent = self.db.get_setting("last_fb_auth_alert_date")
        if last_sent == today_str:
            return False

        await self.notify_callback(
            "Facebook session is not authenticated — Messenger polling is paused.\n"
            "Run './start.sh --login' to log in again.",
            reply_markup=None,
            parse_mode=None,
        )
        self.db.set_setting("last_fb_auth_alert_date", today_str)
        return True

    async def run_forever(self, poll_timeout_sec: float = 120.0) -> None:
        """Poll Marketplace messages on fixed wall-clock intervals without queueing missed runs.

        If the Mac was asleep/shut down or a poll times out/fails, missed slots are
        silently ignored and the watcher simply waits for the next scheduled slot.
        """
        interval = max(5, int(self.settings.messenger_poll_interval_sec))
        logger.info(
            "MessengerWatcher started (interval=%ss, daily_summary_hour=%s, skip_missed=true)",
            interval,
            self.settings.daily_summary_hour,
        )
        while True:
            delay = self._seconds_until_next_slot(interval)
            logger.debug("Next MessengerWatcher slot in %.1fs", delay)
            await asyncio.sleep(delay)

            try:
                await asyncio.wait_for(self.poll_once(), timeout=poll_timeout_sec)
            except asyncio.CancelledError:
                raise
            except FacebookAuthError as exc:
                logger.warning(
                    "MessengerWatcher poll skipped: Facebook session is not authenticated (%s). "
                    "Run './start.sh --login' to log in.",
                    exc,
                )
                try:
                    await self._maybe_notify_auth_error(str(exc))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Failed sending Facebook auth expiry alert")
            except asyncio.TimeoutError:
                logger.warning(
                    "MessengerWatcher.poll_once() timed out after %.0fs; skipping until next slot",
                    poll_timeout_sec,
                )
            except Exception:
                logger.exception(
                    "Error during MessengerWatcher.poll_once(); skipping until next slot"
                )

            try:
                await asyncio.wait_for(
                    self.maybe_send_daily_summary(), timeout=60.0
                )
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                logger.warning(
                    "MessengerWatcher.maybe_send_daily_summary() timed out; skipping until next slot"
                )
            except Exception:
                logger.exception(
                    "Error during MessengerWatcher.maybe_send_daily_summary(); skipping until next slot"
                )
