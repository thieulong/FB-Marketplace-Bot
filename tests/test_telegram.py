"""Unit tests for the Telegram bot and CLI entrypoint."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from fb_bot.config import Settings
from fb_bot.db import Database
from fb_bot.fb_client import FacebookAuthError
from fb_bot.main import configure_logging, main as cli_main
from fb_bot.messenger_watcher import MessengerWatcher
from fb_bot.models import (
    DealAnalysis,
    IncomingMessage,
    ListingDraft,
    PublishResult,
    ReplyClassification,
    ScrapedListing,
)
from fb_bot.telegram_bot import (
    MAX_PHOTOS,
    WELCOME_MESSAGE,
    MarketplaceBot,
    compute_days_unsold,
    compute_rrp_discount_label,
    extract_marketplace_url,
    format_deal_analysis,
    format_draft_preview,
    parse_price_input,
)


def make_settings(tmp_path: Path, allowed_user_id: int = 123456) -> Settings:
    data_dir = tmp_path / "data"
    return Settings(
        telegram_bot_token="123456:TEST_TOKEN",
        allowed_telegram_user_id=allowed_user_id,
        data_dir=data_dir,
        db_path=data_dir / "bot.db",
        fb_profile_dir=data_dir / "fb_profile",
        photos_dir=data_dir / "photos",
        screenshots_dir=data_dir / "screenshots",
    )


def make_draft(
    photo_paths: list[str] | None = None,
    *,
    title: str = "Sony WH-1000XM5 Headphones",
    price: int = 320,
    used_web_search: bool = True,
) -> ListingDraft:
    return ListingDraft(
        title=title,
        price=price,
        currency="AUD",
        category="Electronics",
        condition="Used - Like New",
        description="- Great noise cancellation\n- Includes case & USB-C cable",
        location="Sydney, NSW",
        photo_paths=photo_paths or ["/tmp/photo_01.jpg"],
        user_notes="Barely used",
        used_web_search=used_web_search,
        pricing_notes="Based on recent AU sold listings + 10% buffer",
        estimated_market_price=290,
    )


def make_fake_photo_size(content: bytes = b"fake-jpeg-bytes") -> SimpleNamespace:
    async def download_to_drive(custom_path: str) -> str:
        p = Path(custom_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        return str(p)

    tg_file = SimpleNamespace(download_to_drive=AsyncMock(side_effect=download_to_drive))
    return SimpleNamespace(get_file=AsyncMock(return_value=tg_file))


def make_message(
    *,
    text: str | None = None,
    caption: str | None = None,
    photo: list | None = None,
    media_group_id: str | None = None,
    chat_id: int = 1001,
) -> SimpleNamespace:
    status_msg = SimpleNamespace(
        message_id=999,
        edit_text=AsyncMock(),
    )
    return SimpleNamespace(
        chat_id=chat_id,
        text=text,
        caption=caption,
        photo=photo or [],
        media_group_id=media_group_id,
        reply_text=AsyncMock(return_value=status_msg),
        reply_photo=AsyncMock(),
        _status_msg=status_msg,
    )


def make_update(
    *,
    user_id: int = 123456,
    message: SimpleNamespace | None = None,
    callback_query: SimpleNamespace | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id, username="tester"),
        message=message,
        callback_query=callback_query,
    )


def make_callback_query(data: str, message: SimpleNamespace | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        data=data,
        message=message or make_message(),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
    )


def make_context(args: list[str] | None = None) -> SimpleNamespace:
    return SimpleNamespace(args=args or [])


@pytest.fixture
def bot_bundle(tmp_path: Path):
    settings = make_settings(tmp_path)
    db = Database(settings.db_path)
    db.init_db()

    vision_service = SimpleNamespace(
        generate_draft=AsyncMock(return_value=make_draft()),
        refine_draft=AsyncMock(),
        classify_and_draft_reply=AsyncMock(
            return_value=ReplyClassification(
                intent="availability",
                is_simple_availability=True,
                suggested_reply="Hi! Yes, still available. Pickup in Sydney, NSW.",
                confidence=0.99,
            )
        ),
        evaluate_marketplace_deal=AsyncMock(
            return_value=DealAnalysis(
                url="https://www.facebook.com/marketplace/item/1234567890/",
                item_name="Sony WH-1000XM5 Headphones",
                asking_price=240,
                currency="AUD",
                verdict="Great Deal",
                original_retail_price="$549 AUD (JB Hi-Fi)",
                used_market_range="$280 - $340 AUD",
                suggested_offer=210,
                suggested_offer_note="Quick cash pickup discount (~12% off asking)",
                bargain_message="Hi! Would you take $210 cash for pickup today?",
                reasoning="- Priced well below typical AU used range\n- Good condition with case included",
                used_web_search=True,
                sources=["https://www.jbhifi.com.au"],
            )
        ),
    )
    fb_client = SimpleNamespace(
        check_session=AsyncMock(return_value=True),
        publish_listing=AsyncMock(
            return_value=PublishResult(
                success=True,
                listing_url="https://www.facebook.com/marketplace/item/999888777/",
            )
        ),
        poll_marketplace_messages=AsyncMock(return_value=[]),
        send_messenger_reply=AsyncMock(return_value=PublishResult(success=True)),
        fetch_my_listings=AsyncMock(return_value=[]),
        fetch_marketplace_listing=AsyncMock(
            return_value=ScrapedListing(
                url="https://www.facebook.com/marketplace/item/1234567890/",
                title="Sony WH-1000XM5 Headphones",
                asking_price=240,
                price_text="AU$240",
                condition="Used - Like New",
                location="Sydney, NSW",
                description="Barely used, includes case.",
                seller_name="Alex",
            )
        ),
        close=AsyncMock(),
    )
    notify_mock = AsyncMock()
    watcher = MessengerWatcher(
        settings=settings,
        db=db,
        vision_service=vision_service,
        fb_client=fb_client,
        notify_callback=notify_mock,
    )
    bot = MarketplaceBot(
        settings=settings,
        db=db,
        vision_service=vision_service,
        fb_client=fb_client,
        watcher=watcher,
        media_group_debounce_sec=0.05,
    )
    bot._test_notify_mock = notify_mock  # type: ignore[attr-defined]
    return bot, db, vision_service, fb_client, settings


# ----------------------------------------------------------------------
# Security: unauthorized user rejection
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unauthorized_user_is_rejected_everywhere(bot_bundle):
    bot, _db, vision_service, fb_client, _settings = bot_bundle
    unauth_id = 999999

    # Command
    msg = make_message(text="/start")
    await bot.cmd_start(make_update(user_id=unauth_id, message=msg), make_context())
    msg.reply_text.assert_not_awaited()

    # Photo
    photo_msg = make_message(photo=[make_fake_photo_size()])
    await bot.handle_photo(
        make_update(user_id=unauth_id, message=photo_msg), make_context()
    )
    vision_service.generate_draft.assert_not_awaited()
    photo_msg.reply_text.assert_not_awaited()

    # Text
    text_msg = make_message(text="hello")
    await bot.handle_text(
        make_update(user_id=unauth_id, message=text_msg), make_context()
    )
    text_msg.reply_text.assert_not_awaited()

    # Callback
    query = make_callback_query("action:publish")
    await bot.handle_callback(
        make_update(user_id=unauth_id, callback_query=query), make_context()
    )
    query.answer.assert_not_awaited()
    fb_client.publish_listing.assert_not_awaited()


# ----------------------------------------------------------------------
# Photo intake & media-group album batching up to 10 photos
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_media_group_album_batches_and_caps_at_10_photos(bot_bundle):
    bot, _db, vision_service, _fb_client, settings = bot_bundle

    async def fake_generate(photo_paths: list[str], user_notes: str = "") -> ListingDraft:
        return make_draft(photo_paths=photo_paths)

    vision_service.generate_draft.side_effect = fake_generate

    # Send 12 photos in the same media group, with caption on the first photo
    first_msg = None
    for idx in range(12):
        msg = make_message(
            photo=[make_fake_photo_size(f"img-{idx}".encode())],
            caption="Includes original box" if idx == 0 else None,
            media_group_id="album_42",
        )
        if first_msg is None:
            first_msg = msg
        await bot.handle_photo(make_update(message=msg), make_context())

    # Wait for debounce flush (0.05s) to complete
    await asyncio.sleep(0.15)

    vision_service.generate_draft.assert_awaited_once()
    called_paths, called_kwargs = (
        vision_service.generate_draft.call_args.args[0],
        vision_service.generate_draft.call_args.kwargs,
    )
    assert len(called_paths) == MAX_PHOTOS
    assert called_kwargs["user_notes"] == "Includes original box"
    for p in called_paths:
        assert Path(p).is_file()
        assert Path(p).is_relative_to(settings.photos_dir)

    assert bot._active_session is not None
    assert len(bot._active_session.draft.photo_paths) == MAX_PHOTOS
    first_msg._status_msg.edit_text.assert_awaited_once()
    preview_html = first_msg._status_msg.edit_text.call_args.args[0]
    assert "web search used" in preview_html
    assert "Sony WH-1000XM5 Headphones" in preview_html


# ----------------------------------------------------------------------
# Inline button edits & AI refine state transitions
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inline_field_edits_condition_picker_and_ai_refine(bot_bundle):
    bot, _db, vision_service, _fb_client, _settings = bot_bundle

    # Start with a single photo to create an active session
    photo_msg = make_message(photo=[make_fake_photo_size()], caption="Pickup Sydney")
    await bot.handle_photo(make_update(message=photo_msg), make_context())
    assert bot._active_session is not None

    # 1. Tap Edit Price -> send invalid price -> send valid price "$275"
    q_price = make_callback_query("edit:price")
    await bot.handle_callback(make_update(callback_query=q_price), make_context())
    assert bot._active_session.pending_action == "edit:price"

    bad_price_msg = make_message(text="not-a-number")
    await bot.handle_text(make_update(message=bad_price_msg), make_context())
    assert bot._active_session.pending_action == "edit:price"
    assert bot._active_session.draft.price == 320

    good_price_msg = make_message(text="$275")
    await bot.handle_text(make_update(message=good_price_msg), make_context())
    assert bot._active_session.pending_action is None
    assert bot._active_session.draft.price == 275
    assert "$275 AUD" in good_price_msg.reply_text.call_args.args[0]

    # 2. Tap Edit Condition -> pick "Used - Good"
    q_cond = make_callback_query("edit:condition")
    await bot.handle_callback(make_update(callback_query=q_cond), make_context())
    q_cond.edit_message_reply_markup.assert_awaited_once()

    q_pick = make_callback_query("cond:Used - Good")
    await bot.handle_callback(make_update(callback_query=q_pick), make_context())
    assert bot._active_session.draft.condition == "Used - Good"
    assert "Used - Good" in q_pick.edit_message_text.call_args.args[0]

    # 3. Tap AI Refine -> send instruction -> calls vision_service.refine_draft
    refined_draft = make_draft(title="Sony XM5 — Quick Sale", price=250)
    vision_service.refine_draft.return_value = refined_draft

    q_refine = make_callback_query("action:refine")
    await bot.handle_callback(make_update(callback_query=q_refine), make_context())
    assert bot._active_session.pending_action == "refine"

    refine_msg = make_message(text="Drop price to $250 and say quick sale")
    await bot.handle_text(make_update(message=refine_msg), make_context())
    vision_service.refine_draft.assert_awaited_once()
    assert bot._active_session.pending_action is None
    assert bot._active_session.draft.title == "Sony XM5 — Quick Sale"
    assert bot._active_session.draft.price == 250


# ----------------------------------------------------------------------
# Approve & Publish: success & failure with screenshot
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approve_and_publish_success_saves_to_db(bot_bundle):
    bot, db, _vision_service, fb_client, _settings = bot_bundle

    photo_msg = make_message(photo=[make_fake_photo_size()])
    await bot.handle_photo(make_update(message=photo_msg), make_context())
    assert bot._active_session is not None

    q_pub = make_callback_query("action:publish")
    await bot.handle_callback(make_update(callback_query=q_pub), make_context())

    # First edit must show publishing status, second edit shows confirmation
    assert q_pub.edit_message_text.await_count == 2
    assert (
        q_pub.edit_message_text.call_args_list[0].args[0]
        == "Publishing to Facebook Marketplace..."
    )
    confirm_text = q_pub.edit_message_text.call_args_list[1].args[0]
    assert "Published to Facebook Marketplace" in confirm_text
    assert "https://www.facebook.com/marketplace/item/999888777/" in confirm_text

    fb_client.publish_listing.assert_awaited_once()
    assert bot._active_session is None

    # Verify persisted in real SQLite Database
    active = db.list_active_listings()
    assert len(active) == 1
    assert active[0].title == "Sony WH-1000XM5 Headphones"
    assert active[0].price == 320
    assert (
        active[0].listing_url
        == "https://www.facebook.com/marketplace/item/999888777/"
    )


@pytest.mark.asyncio
async def test_approve_and_publish_failure_sends_error_and_screenshot_keeps_draft(
    bot_bundle, tmp_path: Path
):
    bot, db, _vision_service, fb_client, _settings = bot_bundle

    screenshot = tmp_path / "failure.png"
    screenshot.write_bytes(b"\x89PNG\r\n\x1a\nfakedata")

    fb_client.publish_listing.return_value = PublishResult(
        success=False,
        error="Facebook session expired (login redirect)",
        screenshot_path=str(screenshot),
    )

    photo_msg = make_message(photo=[make_fake_photo_size()])
    await bot.handle_photo(make_update(message=photo_msg), make_context())
    assert bot._active_session is not None

    q_pub = make_callback_query("action:publish")
    await bot.handle_callback(make_update(callback_query=q_pub), make_context())

    # Draft must remain active for retry/cancel, and nothing saved to DB
    assert bot._active_session is not None
    assert db.list_active_listings() == []

    failure_text = q_pub.edit_message_text.call_args_list[1].args[0]
    assert "Publish failed" in failure_text
    assert "Facebook session expired" in failure_text

    # Failure screenshot sent
    q_pub.message.reply_photo.assert_awaited_once()
    assert "Facebook session expired" in q_pub.message.reply_photo.call_args.kwargs["caption"]


# ----------------------------------------------------------------------
# Commands: /listings, /sold, /cancel
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_listings_and_sold_commands(bot_bundle):
    bot, db, _vision_service, _fb_client, _settings = bot_bundle

    # Empty state
    empty_msg = make_message(text="/listings")
    await bot.cmd_listings(make_update(message=empty_msg), make_context())
    assert "No active listings" in empty_msg.reply_text.call_args.args[0]

    # Create a listing in DB
    listing_id = db.create_listing(
        make_draft(title="IKEA Markus Chair", price=140),
        "https://www.facebook.com/marketplace/item/123/",
    )

    list_msg = make_message(text="/listings")
    await bot.cmd_listings(make_update(message=list_msg), make_context())
    list_text = list_msg.reply_text.call_args.args[0]
    assert f"#{listing_id}" in list_text
    assert "IKEA Markus Chair" in list_text
    assert "$140 AUD" in list_text
    assert "Today" in list_text

    # Invalid /sold usage
    bad_sold = make_message(text="/sold")
    await bot.cmd_sold(make_update(message=bad_sold), make_context(args=[]))
    assert "Usage: /sold" in bad_sold.reply_text.call_args.args[0]

    # Mark sold
    sold_msg = make_message(text=f"/sold {listing_id}")
    await bot.cmd_sold(
        make_update(message=sold_msg), make_context(args=[str(listing_id)])
    )
    assert f"Listing #{listing_id} marked as sold." in sold_msg.reply_text.call_args.args[0]
    assert db.list_active_listings() == []

    # Non-existent ID
    missing_msg = make_message(text="/sold 99999")
    await bot.cmd_sold(
        make_update(message=missing_msg), make_context(args=["99999"])
    )
    assert "not found" in missing_msg.reply_text.call_args.args[0]


# ----------------------------------------------------------------------
# Helpers & CLI --check
# ----------------------------------------------------------------------


def test_helper_functions():
    assert parse_price_input("$150") == 150
    assert parse_price_input("1,250 AUD") == 1250
    assert parse_price_input("0") == 0
    assert parse_price_input("-10") is None
    assert parse_price_input("free") is None

    three_days_ago = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    assert compute_days_unsold(three_days_ago) == 3

    preview = format_draft_preview(make_draft(used_web_search=False))
    assert "local estimate" in preview
    assert "$320 AUD" in preview


def test_cli_dry_check_exits_zero():
    assert cli_main(["--dry-check"]) == 0


# ----------------------------------------------------------------------
# Phase 2: MessengerWatcher modes (semi_auto, approval, dry_run)
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_watcher_semi_auto_auto_replies_simple_and_queues_offer(bot_bundle):
    bot, db, vision_service, fb_client, _settings = bot_bundle
    watcher = bot.watcher
    notify = bot._test_notify_mock
    assert watcher is not None

    db.create_listing(make_draft(title="IKEA Markus Chair", price=140), None)

    simple_msg = IncomingMessage(
        thread_id="thread_1",
        buyer_name="Alice",
        listing_title="IKEA Markus Chair",
        message_text="Hi, is this still available?",
        message_id="ext_1",
    )
    offer_msg = IncomingMessage(
        thread_id="thread_2",
        buyer_name="Bob",
        listing_title="IKEA Markus Chair",
        message_text="Would you take $90 cash today?",
        message_id="ext_2",
    )

    vision_service.classify_and_draft_reply.side_effect = [
        ReplyClassification(
            intent="availability",
            is_simple_availability=True,
            suggested_reply="Hi Alice, yes it is still available! Pickup in Sydney, NSW.",
            confidence=0.98,
        ),
        ReplyClassification(
            intent="offer",
            is_simple_availability=False,
            suggested_reply="Thanks Bob, best I can do is $125.",
            confidence=0.85,
        ),
    ]
    fb_client.poll_marketplace_messages.return_value = [simple_msg, offer_msg]

    processed = await watcher.poll_once()
    assert processed == 2

    # Simple availability auto-sent; offer queued for approval
    fb_client.send_messenger_reply.assert_awaited_once_with(
        "thread_1", "Hi Alice, yes it is still available! Pickup in Sydney, NSW."
    )
    pending = db.list_pending_replies()
    assert len(pending) == 1
    assert pending[0].buyer_name == "Bob"
    assert pending[0].thread_id == "thread_2"
    assert notify.await_count == 2
    assert "Auto-Replied" in notify.call_args_list[0].args[0]
    assert notify.call_args_list[1].kwargs["reply_markup"] is not None

    # Idempotency: polling the same messages again processes 0
    processed_again = await watcher.poll_once()
    assert processed_again == 0


@pytest.mark.asyncio
async def test_watcher_approval_mode_queues_even_simple_availability(bot_bundle):
    bot, db, vision_service, fb_client, _settings = bot_bundle
    watcher = bot.watcher
    notify = bot._test_notify_mock
    assert watcher is not None

    db.set_setting("responder_mode", "approval")
    fb_client.poll_marketplace_messages.return_value = [
        IncomingMessage(
            thread_id="thread_3",
            buyer_name="Carol",
            listing_title="Sony WH-1000XM5 Headphones",
            message_text="Still available?",
            message_id="ext_3",
        )
    ]

    processed = await watcher.poll_once()
    assert processed == 1
    fb_client.send_messenger_reply.assert_not_awaited()
    assert len(db.list_pending_replies()) == 1
    assert notify.call_args.kwargs["reply_markup"] is not None


@pytest.mark.asyncio
async def test_watcher_dry_run_never_sends_or_queues(bot_bundle):
    bot, db, _vision_service, fb_client, _settings = bot_bundle
    watcher = bot.watcher
    notify = bot._test_notify_mock
    assert watcher is not None

    db.set_setting("responder_mode", "dry_run")
    fb_client.poll_marketplace_messages.return_value = [
        IncomingMessage(
            thread_id="thread_4",
            buyer_name="Dave",
            listing_title="Desk Lamp",
            message_text="Is this available?",
            message_id="ext_4",
        )
    ]

    processed = await watcher.poll_once()
    assert processed == 1
    fb_client.send_messenger_reply.assert_not_awaited()
    assert db.list_pending_replies() == []
    assert "[DRY RUN]" in notify.call_args.args[0]


# ----------------------------------------------------------------------
# Phase 2: Pending reply callbacks (Approve, Edit, Ignore) & Auth
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pending_reply_approve_edit_and_ignore_callbacks(bot_bundle):
    bot, db, _vision_service, fb_client, _settings = bot_bundle

    # Create 3 pending replies
    r1 = db.create_pending_reply(
        "t1", "Buyer1", None, "Bike", "Take $100?", "Can do $120."
    )
    r2 = db.create_pending_reply(
        "t2", "Buyer2", None, "Bike", "Pickup tonight?", "Sure, 7pm works."
    )
    r3 = db.create_pending_reply(
        "t3", "Buyer3", None, "Bike", "Trade for toaster?", "No thanks."
    )

    # Unauthorized user rejected on reply callback
    unauth_q = make_callback_query(f"reply:approve:{r1}")
    await bot.handle_callback(
        make_update(user_id=999999, callback_query=unauth_q), make_context()
    )
    unauth_q.answer.assert_not_awaited()
    fb_client.send_messenger_reply.assert_not_awaited()

    # 1. Approve & Send r1
    q_app = make_callback_query(f"reply:approve:{r1}")
    await bot.handle_callback(make_update(callback_query=q_app), make_context())
    fb_client.send_messenger_reply.assert_awaited_once_with("t1", "Can do $120.")
    assert db.get_pending_reply(r1).status == "sent"

    # 2. Edit Reply r2 -> next text message sends edited reply
    q_edit = make_callback_query(f"reply:edit:{r2}")
    await bot.handle_callback(make_update(callback_query=q_edit), make_context())
    assert bot._pending_reply_edit_id == r2

    edit_text_msg = make_message(text="How about 6:30pm near station?")
    await bot.handle_text(make_update(message=edit_text_msg), make_context())
    assert bot._pending_reply_edit_id is None
    fb_client.send_messenger_reply.assert_awaited_with(
        "t2", "How about 6:30pm near station?"
    )
    updated_r2 = db.get_pending_reply(r2)
    assert updated_r2.status == "sent"
    assert updated_r2.suggested_reply == "How about 6:30pm near station?"

    # 3. Ignore r3
    q_ign = make_callback_query(f"reply:ignore:{r3}")
    await bot.handle_callback(make_update(callback_query=q_ign), make_context())
    assert db.get_pending_reply(r3).status == "ignored"
    assert db.list_pending_replies() == []


# ----------------------------------------------------------------------
# Phase 2: /mode, /chats, /poll commands & Daily Unsold Summary
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mode_inquiries_and_poll_commands(bot_bundle):
    bot, db, _vision_service, fb_client, _settings = bot_bundle

    # /mode show default
    m1 = make_message(text="/mode")
    await bot.cmd_mode(make_update(message=m1), make_context(args=[]))
    assert "semi_auto" in m1.reply_text.call_args.args[0]

    # /mode set approval
    m2 = make_message(text="/mode approval")
    await bot.cmd_mode(make_update(message=m2), make_context(args=["approval"]))
    assert db.get_setting("responder_mode") == "approval"
    assert "approval" in m2.reply_text.call_args.args[0]

    # /mode invalid
    m3 = make_message(text="/mode bogus")
    await bot.cmd_mode(make_update(message=m3), make_context(args=["bogus"]))
    assert "Invalid mode" in m3.reply_text.call_args.args[0]

    # /poll invokes watcher.poll_once()
    fb_client.poll_marketplace_messages.return_value = [
        IncomingMessage(
            thread_id="t_poll",
            buyer_name="Eve",
            listing_title="Lamp",
            message_text="Is it LED?",
            message_id="ext_poll_1",
        )
    ]
    p_msg = make_message(text="/poll")
    await bot.cmd_poll(make_update(message=p_msg), make_context())
    assert "Processed 1 new message(s)." in p_msg._status_msg.edit_text.call_args.args[0]

    # /chats shows Eve & pending reply
    inq_msg = make_message(text="/chats")
    await bot.cmd_inquiries(make_update(message=inq_msg), make_context())
    inq_text = inq_msg.reply_text.call_args.args[0]
    assert "Eve" in inq_text
    assert "Pending Replies (1)" in inq_text


@pytest.mark.asyncio
async def test_daily_unsold_summary_runs_once_per_day_after_configured_hour(bot_bundle):
    bot, db, _vision_service, _fb_client, settings = bot_bundle
    watcher = bot.watcher
    notify = bot._test_notify_mock
    assert watcher is not None

    db.create_listing(make_draft(title="Standing Desk", price=280), None)

    # Before daily_summary_hour (default 9) -> should not send
    early = datetime(2026, 5, 10, settings.daily_summary_hour - 1, 30)
    assert await watcher.maybe_send_daily_summary(now=early) is False
    notify.assert_not_awaited()

    # At daily_summary_hour -> sends once
    on_time = datetime(2026, 5, 10, settings.daily_summary_hour, 5)
    assert await watcher.maybe_send_daily_summary(now=on_time) is True
    notify.assert_awaited_once()
    assert "Standing Desk" in notify.call_args.args[0]

    # Later same day -> does not send again
    later_same_day = datetime(2026, 5, 10, settings.daily_summary_hour + 3, 0)
    assert await watcher.maybe_send_daily_summary(now=later_same_day) is False
    assert notify.await_count == 1


@pytest.mark.asyncio
async def test_daily_unsold_summary_skips_missed_hour_after_shutdown(bot_bundle):
    bot, db, _vision_service, _fb_client, settings = bot_bundle
    watcher = bot.watcher
    notify = bot._test_notify_mock
    assert watcher is not None

    db.create_listing(make_draft(title="Standing Desk", price=280), None)

    # Mac was off during daily_summary_hour (9) and woke up at 14:00 -> skip missed summary
    missed = datetime(2026, 5, 11, settings.daily_summary_hour + 5, 10)
    assert await watcher.maybe_send_daily_summary(now=missed) is False
    notify.assert_not_awaited()


def test_seconds_until_next_slot_aligns_to_next_hour_without_backlog():
    # At 10:15:00 -> 45 minutes (2700s) until 11:00:00
    t_mid = datetime(2026, 5, 10, 10, 15, 0)
    assert MessengerWatcher._seconds_until_next_slot(3600, now=t_mid) == pytest.approx(2700.0)

    # Right on the hour 10:00:00 -> full 3600s until 11:00:00 (no tight loop)
    t_exact = datetime(2026, 5, 10, 10, 0, 0)
    assert MessengerWatcher._seconds_until_next_slot(3600, now=t_exact) == pytest.approx(3600.0)


# ----------------------------------------------------------------------
# Deal Checker: /deal command, direct link detection, errors & state safety
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_direct_marketplace_url_triggers_deal_analysis_and_formats_report(
    bot_bundle,
):
    bot, _db, vision_service, fb_client, _settings = bot_bundle
    url = "https://www.facebook.com/marketplace/item/1234567890/"

    msg = make_message(text=f"Check this out: {url}")
    await bot.handle_text(make_update(message=msg), make_context())

    # Quick status message sent first
    msg.reply_text.assert_awaited_once_with(
        "Checking this Marketplace listing & AU market prices..."
    )
    fb_client.fetch_marketplace_listing.assert_awaited_once_with(url)
    vision_service.evaluate_marketplace_deal.assert_awaited_once()

    # Final HTML report edited into status message
    msg._status_msg.edit_text.assert_awaited_once()
    report_html = msg._status_msg.edit_text.call_args.args[0]
    assert "🟢 Great Deal" in report_html
    assert "Sony WH-1000XM5 Headphones" in report_html
    assert "<b>Asking Price:</b> $240 AUD" in report_html
    assert "<b>Original Price (RRP):</b> $549 AUD (JB Hi-Fi) (56% off)" in report_html
    assert "<b>Typical Used Market:</b> $280 - $340 AUD" in report_html
    assert "<b>Suggested Bargain Offer:</b> $210 AUD" in report_html
    assert "Quick cash pickup discount" not in report_html
    assert "<b>Reasoning:</b>" in report_html
    assert "• Priced well below typical AU used range" in report_html
    assert "Suggested Bargain Message" not in report_html
    assert "<code>" not in report_html
    assert "<b>Cool Features:</b>" not in report_html
    assert "<b>Cheaper Sources:</b>" not in report_html
    assert msg._status_msg.edit_text.call_args.kwargs["parse_mode"] == "HTML"


@pytest.mark.asyncio
async def test_cmd_deal_with_url_and_missing_url_usage(bot_bundle):
    bot, _db, vision_service, fb_client, _settings = bot_bundle

    # /deal without URL -> usage message
    empty_msg = make_message(text="/deal")
    await bot.cmd_deal(make_update(message=empty_msg), make_context(args=[]))
    assert "Usage: /deal" in empty_msg.reply_text.call_args.args[0]
    fb_client.fetch_marketplace_listing.assert_not_awaited()
    vision_service.evaluate_marketplace_deal.assert_not_awaited()

    # /deal with non-Marketplace URL -> usage message
    bad_msg = make_message(text="/deal https://example.com/item/1")
    await bot.cmd_deal(
        make_update(message=bad_msg),
        make_context(args=["https://example.com/item/1"]),
    )
    assert "Usage: /deal" in bad_msg.reply_text.call_args.args[0]
    fb_client.fetch_marketplace_listing.assert_not_awaited()

    # /deal with valid mobile FB Marketplace URL
    mobile_url = "https://m.facebook.com/marketplace/item/555666777/?ref=share"
    ok_msg = make_message(text=f"/deal {mobile_url}")
    await bot.cmd_deal(
        make_update(message=ok_msg),
        make_context(args=[mobile_url]),
    )
    fb_client.fetch_marketplace_listing.assert_awaited_once_with(mobile_url)
    vision_service.evaluate_marketplace_deal.assert_awaited_once()
    assert "🟢 Great Deal" in ok_msg._status_msg.edit_text.call_args.args[0]


@pytest.mark.asyncio
async def test_deal_check_scrape_error_reports_cleanly_without_calling_llm(bot_bundle):
    bot, _db, vision_service, fb_client, _settings = bot_bundle
    url = "https://www.facebook.com/marketplace/item/9999/"

    fb_client.fetch_marketplace_listing.return_value = ScrapedListing(
        url=url,
        error="Facebook session expired (redirected to login)",
    )

    msg = make_message(text=url)
    await bot.handle_text(make_update(message=msg), make_context())

    fb_client.fetch_marketplace_listing.assert_awaited_once_with(url)
    vision_service.evaluate_marketplace_deal.assert_not_awaited()
    error_reply = msg._status_msg.edit_text.call_args.args[0]
    assert "Facebook session expired" in error_reply
    assert "./start.sh --login" in error_reply


@pytest.mark.asyncio
async def test_deal_check_empty_scrape_without_error_does_not_call_llm(bot_bundle):
    bot, _db, vision_service, fb_client, _settings = bot_bundle
    url = "https://www.facebook.com/marketplace/item/8888/"

    fb_client.fetch_marketplace_listing.return_value = ScrapedListing(url=url)

    msg = make_message(text=f"/deal {url}")
    await bot.cmd_deal(make_update(message=msg), make_context(args=[url]))

    vision_service.evaluate_marketplace_deal.assert_not_awaited()
    error_reply = msg._status_msg.edit_text.call_args.args[0]
    assert "Could not check" in error_reply


@pytest.mark.asyncio
async def test_deal_check_rejects_unauthorized_users(bot_bundle):
    bot, _db, vision_service, fb_client, _settings = bot_bundle
    unauth_id = 999999
    url = "https://www.facebook.com/marketplace/item/1234567890/"

    # Unauthorized /deal command
    cmd_msg = make_message(text=f"/deal {url}")
    await bot.cmd_deal(
        make_update(user_id=unauth_id, message=cmd_msg),
        make_context(args=[url]),
    )
    cmd_msg.reply_text.assert_not_awaited()

    # Unauthorized direct URL message
    txt_msg = make_message(text=url)
    await bot.handle_text(
        make_update(user_id=unauth_id, message=txt_msg),
        make_context(),
    )
    txt_msg.reply_text.assert_not_awaited()
    fb_client.fetch_marketplace_listing.assert_not_awaited()
    vision_service.evaluate_marketplace_deal.assert_not_awaited()


@pytest.mark.asyncio
async def test_sharing_url_during_active_draft_edit_edits_field_instead_of_deal_check(
    bot_bundle,
):
    bot, _db, vision_service, fb_client, _settings = bot_bundle
    url = "https://www.facebook.com/marketplace/item/1234567890/"

    # Start a draft session and enter edit:description state
    photo_msg = make_message(photo=[make_fake_photo_size()])
    await bot.handle_photo(make_update(message=photo_msg), make_context())
    assert bot._active_session is not None

    q_desc = make_callback_query("edit:description")
    await bot.handle_callback(make_update(callback_query=q_desc), make_context())
    assert bot._active_session.pending_action == "edit:description"

    # Send text containing a FB Marketplace URL — must update description, NOT run deal check
    desc_text = f"Similar to {url} but better condition"
    edit_msg = make_message(text=desc_text)
    await bot.handle_text(make_update(message=edit_msg), make_context())

    assert bot._active_session.pending_action is None
    assert bot._active_session.draft.description == desc_text
    fb_client.fetch_marketplace_listing.assert_not_awaited()
    vision_service.evaluate_marketplace_deal.assert_not_awaited()


@pytest.mark.asyncio
async def test_help_command_documents_deal_checker(bot_bundle):
    bot, _db, _vision_service, _fb_client, _settings = bot_bundle
    help_msg = make_message(text="/help")
    await bot.cmd_help(make_update(message=help_msg), make_context())
    help_text = help_msg.reply_text.call_args.args[0]
    assert "/deal" in help_text
    assert "Facebook Marketplace" in help_text


def test_deal_url_extraction_and_verdict_formatting():
    assert (
        extract_marketplace_url(
            "Look at https://fb.com/marketplace/item/424242/."
        )
        == "https://fb.com/marketplace/item/424242/"
    )
    assert (
        extract_marketplace_url(
            "(https://m.facebook.com/marketplace/item/7777?ref=browse)"
        )
        == "https://m.facebook.com/marketplace/item/7777?ref=browse"
    )
    assert extract_marketplace_url("https://www.facebook.com/groups/12345") is None

    for verdict, expected_badge in [
        ("Great Deal", "🟢 Great Deal"),
        ("Fair Deal", "🟡 Fair Deal"),
        ("Overpriced", "🔴 Overpriced"),
        ("Uncertain", "⚪ Uncertain"),
    ]:
        rendered = format_deal_analysis(
            DealAnalysis(
                url="https://www.facebook.com/marketplace/item/1/",
                item_name="Test Item <Special>",
                asking_price=100,
                verdict=verdict,
                original_retail_price="$200 AUD",
                used_market_range="$90 - $120 AUD",
                suggested_offer=85,
                bargain_message="Hi, would you take $85?",
                reasoning="Fair price",
            )
        )
        assert expected_badge in rendered
        assert "Test Item &lt;Special&gt;" in rendered
        assert "<b>Original Price (RRP):</b> $200 AUD (50% off)" in rendered
        assert "Suggested Bargain Message" not in rendered
        assert "<code>" not in rendered


def test_deal_discount_percentage_calculation():
    assert compute_rrp_discount_label(150, "$250 AUD") == "(40% off)"
    assert compute_rrp_discount_label(300, "$250 AUD") == "(+20% over RRP)"
    assert compute_rrp_discount_label(250, "$250 AUD") == "(0% off)"
    assert compute_rrp_discount_label(1000, "$1,250 AUD") == "(20% off)"
    assert compute_rrp_discount_label(250, "$450-$550 AUD") == "(50% off)"
    assert compute_rrp_discount_label(0, "$250 AUD") == "(100% off)"
    assert compute_rrp_discount_label(150, "Unknown") == ""
    assert compute_rrp_discount_label(None, "$250 AUD") == ""

    over_rendered = format_deal_analysis(
        DealAnalysis(
            url="https://www.facebook.com/marketplace/item/2/",
            item_name="Overpriced Gadget",
            asking_price=300,
            verdict="Overpriced",
            original_retail_price="$250 AUD",
            used_market_range="$150–$200 AUD",
            suggested_offer=170,
            reasoning="- Asking above retail RRP.",
        )
    )
    assert "<b>Original Price (RRP):</b> $250 AUD (+20% over RRP)" in over_rendered
    assert "<b>Suggested Bargain Offer:</b> $170 AUD" in over_rendered


def test_deal_format_optional_cool_features_cheaper_sources_and_no_bargain_message():
    # With cool_features and cheaper_sources
    rich = format_deal_analysis(
        DealAnalysis(
            url="https://www.facebook.com/marketplace/item/3/",
            item_name="Sony WH-1000XM5",
            asking_price=350,
            verdict="Overpriced",
            original_retail_price="$549 AUD",
            used_market_range="$260–$320 AUD",
            suggested_offer=280,
            suggested_offer_note="Should not appear in clean output",
            bargain_message="Hi, would you take $280?",
            reasoning="- Bullet 1\n- Bullet 2\n- Bullet 3\n- Bullet 4 trimmed",
            cool_features=[
                "Class-leading ANC",
                "30h battery life",
                "Multipoint Bluetooth",
            ],
            cheaper_sources=[
                {
                    "title": "eBay AU Used",
                    "url": "https://www.ebay.com.au/itm/123",
                    "price": "$290 AUD",
                },
                {
                    "title": "Gumtree Listing",
                    "url": "https://www.gumtree.com.au/s-ad/456",
                    "price": "",
                },
                {
                    "title": "Bad Link",
                    "url": "javascript:alert(1)",
                    "price": "$1",
                },
            ],
        )
    )
    assert "<b>Reasoning:</b>" in rich
    assert "• Bullet 3" in rich
    assert "Bullet 4 trimmed" not in rich
    assert "<b>Cool Features:</b>" in rich
    assert "• Class-leading ANC" in rich
    assert "• 30h battery life" in rich
    assert "<b>Cheaper Sources:</b>" in rich
    assert '• <a href="https://www.ebay.com.au/itm/123">eBay AU Used</a> — $290 AUD' in rich
    assert '• <a href="https://www.gumtree.com.au/s-ad/456">Gumtree Listing</a>' in rich
    assert "javascript:alert" not in rich
    assert "Suggested Bargain Message" not in rich
    assert "<code>" not in rich
    assert "Should not appear in clean output" not in rich

    # Without cool_features or cheaper_sources -> sections omitted
    plain = format_deal_analysis(
        DealAnalysis(
            url="https://www.facebook.com/marketplace/item/4/",
            item_name="Basic Wooden Chair",
            asking_price=40,
            verdict="Fair Deal",
            original_retail_price="$80 AUD",
            used_market_range="$30–$50 AUD",
            suggested_offer=30,
            reasoning="- Fair price for a basic chair.",
            cool_features=[],
            cheaper_sources=[],
        )
    )
    assert "<b>Original Price (RRP):</b> $80 AUD (50% off)" in plain
    assert "<b>Cool Features:</b>" not in plain
    assert "<b>Cheaper Sources:</b>" not in plain


# ----------------------------------------------------------------------
# Regression tests: FacebookAuthError, default location prompt, log safety
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cmd_poll_handles_facebook_auth_error(bot_bundle):
    bot, _db, _vision_service, fb_client, _settings = bot_bundle
    fb_client.poll_marketplace_messages.side_effect = FacebookAuthError(
        "Facebook session is not logged in."
    )

    msg = make_message(text="/poll")
    await bot.cmd_poll(make_update(message=msg), make_context())

    msg._status_msg.edit_text.assert_awaited_once_with(
        "Facebook session is not authenticated. Run './start.sh --login' to log in."
    )


@pytest.mark.asyncio
async def test_messenger_watcher_auth_error_notifies_at_most_once_per_day(bot_bundle):
    bot, _db, _vision_service, _fb_client, _settings = bot_bundle
    watcher = bot.watcher
    assert watcher is not None
    notify_mock = bot._test_notify_mock

    day1_morning = datetime(2026, 12, 9, 9, 0, 0)
    day1_afternoon = datetime(2026, 12, 9, 14, 0, 0)
    day2_morning = datetime(2026, 12, 10, 9, 0, 0)

    sent1 = await watcher._maybe_notify_auth_error("missing c_user", now=day1_morning)
    sent2 = await watcher._maybe_notify_auth_error("missing c_user", now=day1_afternoon)
    sent3 = await watcher._maybe_notify_auth_error("missing c_user", now=day2_morning)

    assert sent1 is True
    assert sent2 is False
    assert sent3 is True
    assert notify_mock.await_count == 2
    assert "./start.sh --login" in notify_mock.call_args_list[0].args[0]


@pytest.mark.asyncio
async def test_edit_location_prompt_uses_configured_default_location(tmp_path: Path):
    settings = make_settings(tmp_path)
    settings.default_location = "Melbourne, VIC"
    db = Database(settings.db_path)
    db.init_db()
    vision_service = SimpleNamespace(generate_draft=AsyncMock(return_value=make_draft()))
    fb_client = SimpleNamespace()
    bot = MarketplaceBot(
        settings=settings,
        db=db,
        vision_service=vision_service,  # type: ignore[arg-type]
        fb_client=fb_client,  # type: ignore[arg-type]
    )

    photo_msg = make_message(photo=[make_fake_photo_size()])
    await bot.handle_photo(make_update(message=photo_msg), make_context())

    query = make_callback_query("edit:location")
    await bot.handle_callback(make_update(callback_query=query), make_context())

    prompt_text = query.message.reply_text.call_args.args[0]
    assert "Melbourne, VIC" in prompt_text
    assert "Sydney, NSW" not in prompt_text


def test_configure_logging_silences_httpx_and_httpcore():
    import logging

    configure_logging("INFO")
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


@pytest.mark.asyncio
async def test_edit_location_updates_draft_location_and_syncs_pickup_line(
    bot_bundle,
):
    bot, _db, vision_service, _fb_client, _settings = bot_bundle
    initial_draft = ListingDraft(
        title="Xiaomi Smart Band 10",
        price=75,
        currency="AUD",
        category="Electronics",
        condition="Used - Good",
        description=(
            "Switched to an Apple Watch so putting this one on sale.\n\n"
            "Cash or PayID both work.\n"
            "Pick up: 123 Example St, Carlton VIC 3053"
        ),
        location="123 Example St, Carlton VIC 3053",
        photo_paths=["/tmp/photo_01.jpg"],
    )
    vision_service.generate_draft.return_value = initial_draft

    photo_msg = make_message(photo=[make_fake_photo_size()])
    await bot.handle_photo(make_update(message=photo_msg), make_context())
    assert bot._active_session is not None

    q_loc = make_callback_query("edit:location")
    await bot.handle_callback(make_update(callback_query=q_loc), make_context())
    assert bot._active_session.pending_action == "edit:location"

    new_loc_msg = make_message(text="Melbourne CBD, VIC 3000")
    await bot.handle_text(make_update(message=new_loc_msg), make_context())

    assert bot._active_session.pending_action is None
    assert bot._active_session.draft.location == "Melbourne CBD, VIC 3000"
    assert (
        bot._active_session.draft.description.splitlines()[-1]
        == "Pick up: Melbourne CBD, VIC 3000"
    )
    assert "123 Example St, Carlton VIC 3053" not in bot._active_session.draft.description
    assert "Cash or PayID both work." in bot._active_session.draft.description
    assert bot._active_session.draft.description.lower().count("pick up:") == 1


# ----------------------------------------------------------------------
# Facebook Marketplace Sync: /sync & /listings auto-sync
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cmd_sync_success_new_and_updated(bot_bundle):
    bot, db, _vision_service, fb_client, _settings = bot_bundle
    synced_items = [
        {
            "title": "Dyson V15 Detect",
            "price": 650,
            "listing_url": "https://www.facebook.com/marketplace/item/111222333/",
            "currency": "AUD",
            "location": "Sydney, NSW",
        },
        {
            "title": "Nintendo Switch OLED",
            "price": 340,
            "listing_url": "https://www.facebook.com/marketplace/item/444555666/",
            "currency": "AUD",
            "location": "Melbourne, VIC",
        },
    ]
    fb_client.fetch_my_listings.return_value = synced_items

    # First sync -> 2 new, 0 updated
    msg1 = make_message(text="/sync")
    await bot.cmd_sync(make_update(message=msg1), make_context())
    msg1.reply_text.assert_awaited_once_with(
        "Syncing your active Facebook Marketplace listings..."
    )
    msg1._status_msg.edit_text.assert_awaited_once_with(
        "Synced 2 listing(s) from Facebook Marketplace (2 new, 0 updated). Use /listings to view them."
    )
    assert len(db.list_active_listings()) == 2

    # Second sync with price change on 1 item -> 0 new, 1 updated
    synced_items[0]["price"] = 600
    msg2 = make_message(text="/sync")
    await bot.cmd_sync(make_update(message=msg2), make_context())
    msg2._status_msg.edit_text.assert_awaited_once_with(
        "Synced 2 listing(s) from Facebook Marketplace (0 new, 1 updated). Use /listings to view them."
    )


@pytest.mark.asyncio
async def test_cmd_sync_handles_facebook_auth_error(bot_bundle):
    bot, _db, _vision_service, fb_client, _settings = bot_bundle
    fb_client.fetch_my_listings.side_effect = FacebookAuthError("session expired")

    msg = make_message(text="/sync")
    await bot.cmd_sync(make_update(message=msg), make_context())

    msg.reply_text.assert_awaited_once_with(
        "Syncing your active Facebook Marketplace listings..."
    )
    msg._status_msg.edit_text.assert_awaited_once_with(
        "Facebook session is not authenticated. Run './start.sh --login' to log in."
    )


@pytest.mark.asyncio
async def test_cmd_sync_rejects_unauthorized_user(bot_bundle):
    bot, _db, _vision_service, fb_client, _settings = bot_bundle
    msg = make_message(text="/sync")
    await bot.cmd_sync(make_update(user_id=999999, message=msg), make_context())

    msg.reply_text.assert_not_awaited()
    fb_client.fetch_my_listings.assert_not_awaited()


@pytest.mark.asyncio
async def test_cmd_listings_auto_syncs_when_local_db_empty_and_renders_items(bot_bundle):
    bot, db, _vision_service, fb_client, _settings = bot_bundle
    fb_client.fetch_my_listings.return_value = [
        {
            "title": "Herman Miller Aeron",
            "price": 780,
            "listing_url": "https://www.facebook.com/marketplace/item/777888999/",
            "currency": "AUD",
            "location": "Sydney, NSW",
        }
    ]

    msg = make_message(text="/listings")
    await bot.cmd_listings(make_update(message=msg), make_context())

    fb_client.fetch_my_listings.assert_awaited_once()
    assert len(db.list_active_listings()) == 1
    rendered = msg.reply_text.call_args.args[0]
    assert "Active Listings (1)" in rendered
    assert "Herman Miller Aeron" in rendered
    assert "$780 AUD" in rendered
    assert "https://www.facebook.com/marketplace/item/777888999/" in rendered


@pytest.mark.asyncio
async def test_cmd_listings_auto_sync_handles_facebook_auth_error(bot_bundle):
    bot, _db, _vision_service, fb_client, _settings = bot_bundle
    fb_client.fetch_my_listings.side_effect = FacebookAuthError("not logged in")

    msg = make_message(text="/listings")
    await bot.cmd_listings(make_update(message=msg), make_context())

    fb_client.fetch_my_listings.assert_awaited_once()
    msg.reply_text.assert_awaited_once_with(
        "No local active listings found, and Facebook session is not authenticated. "
        "Run './start.sh --login' to sync your Facebook listings."
    )


@pytest.mark.asyncio
async def test_cmd_listings_auto_sync_zero_items_replies_clear_message(bot_bundle):
    bot, _db, _vision_service, fb_client, _settings = bot_bundle
    fb_client.fetch_my_listings.return_value = []

    msg = make_message(text="/listings")
    await bot.cmd_listings(make_update(message=msg), make_context())

    fb_client.fetch_my_listings.assert_awaited_once()
    msg.reply_text.assert_awaited_once_with(
        "No active listings found on Facebook Marketplace."
    )


@pytest.mark.asyncio
async def test_help_command_documents_sync(bot_bundle):
    bot, _db, _vision_service, _fb_client, _settings = bot_bundle
    msg = make_message(text="/help")
    await bot.cmd_help(make_update(message=msg), make_context())
    help_text = msg.reply_text.call_args.args[0]
    assert "/sync - Sync your existing Facebook Marketplace listings" in help_text
    assert "/chats - Show buyer inquiries & pending replies" in help_text
    assert "/inquiries" not in help_text


def test_register_handlers_registers_chats_and_inquiries_alias(bot_bundle):
    from telegram.ext import CommandHandler

    bot, _db, _vision_service, _fb_client, _settings = bot_bundle
    added: list[object] = []
    fake_app = SimpleNamespace(add_handler=added.append)
    bot.register_handlers(fake_app)  # type: ignore[arg-type]

    registered_cmds: dict[str, object] = {}
    for handler in added:
        if isinstance(handler, CommandHandler):
            for cmd in handler.commands:
                registered_cmds[cmd] = handler.callback

    assert "chats" in registered_cmds
    assert "inquiries" in registered_cmds
    assert registered_cmds["chats"] == bot.cmd_inquiries
    assert registered_cmds["inquiries"] == bot.cmd_inquiries


# ----------------------------------------------------------------------
# Local media cleanup: session photos & failure screenshots
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cleanup_deletes_session_photos_after_successful_publish(bot_bundle):
    bot, _db, vision_service, _fb_client, settings = bot_bundle

    async def fake_generate(photo_paths: list[str], user_notes: str = "") -> ListingDraft:
        return make_draft(photo_paths=photo_paths)

    vision_service.generate_draft.side_effect = fake_generate

    photo_msg = make_message(photo=[make_fake_photo_size()])
    await bot.handle_photo(make_update(message=photo_msg), make_context())
    assert bot._active_session is not None

    photo_path = Path(bot._active_session.draft.photo_paths[0])
    session_dir = photo_path.parent
    assert photo_path.is_file()
    assert session_dir.is_dir()
    assert session_dir.is_relative_to(settings.photos_dir)

    q_pub = make_callback_query("action:publish")
    await bot.handle_callback(make_update(callback_query=q_pub), make_context())

    assert bot._active_session is None
    assert not photo_path.exists()
    assert not session_dir.exists()
    assert settings.photos_dir.is_dir()


@pytest.mark.asyncio
async def test_cleanup_deletes_session_photos_on_cmd_cancel_and_inline_cancel(bot_bundle):
    bot, _db, vision_service, _fb_client, settings = bot_bundle

    async def fake_generate(photo_paths: list[str], user_notes: str = "") -> ListingDraft:
        return make_draft(photo_paths=photo_paths)

    vision_service.generate_draft.side_effect = fake_generate

    # 1. /cancel command
    msg1 = make_message(photo=[make_fake_photo_size()])
    await bot.handle_photo(make_update(message=msg1), make_context())
    assert bot._active_session is not None
    photo1 = Path(bot._active_session.draft.photo_paths[0])
    dir1 = photo1.parent
    assert photo1.is_file()

    cancel_msg = make_message(text="/cancel")
    await bot.cmd_cancel(make_update(message=cancel_msg), make_context())
    assert bot._active_session is None
    assert not photo1.exists()
    assert not dir1.exists()

    # 2. Inline Cancel button
    msg2 = make_message(photo=[make_fake_photo_size()])
    await bot.handle_photo(make_update(message=msg2), make_context())
    assert bot._active_session is not None
    photo2 = Path(bot._active_session.draft.photo_paths[0])
    dir2 = photo2.parent
    assert photo2.is_file()

    q_cancel = make_callback_query("action:cancel")
    await bot.handle_callback(make_update(callback_query=q_cancel), make_context())
    assert bot._active_session is None
    assert not photo2.exists()
    assert not dir2.exists()
    assert settings.photos_dir.is_dir()


@pytest.mark.asyncio
async def test_cleanup_deletes_previous_session_photos_when_superseded(bot_bundle):
    bot, _db, vision_service, _fb_client, _settings = bot_bundle

    async def fake_generate(photo_paths: list[str], user_notes: str = "") -> ListingDraft:
        return make_draft(photo_paths=photo_paths)

    vision_service.generate_draft.side_effect = fake_generate

    # First session
    msg1 = make_message(photo=[make_fake_photo_size(b"first")])
    await bot.handle_photo(make_update(message=msg1), make_context())
    assert bot._active_session is not None
    first_photo = Path(bot._active_session.draft.photo_paths[0])
    first_dir = first_photo.parent
    assert first_photo.is_file()

    # Second session supersedes the first
    msg2 = make_message(photo=[make_fake_photo_size(b"second")])
    await bot.handle_photo(make_update(message=msg2), make_context())
    assert bot._active_session is not None
    second_photo = Path(bot._active_session.draft.photo_paths[0])
    second_dir = second_photo.parent

    assert not first_photo.exists()
    assert not first_dir.exists()
    assert second_photo.is_file()
    assert second_dir.is_dir()


@pytest.mark.asyncio
async def test_cleanup_deletes_downloaded_photos_when_generate_draft_fails(bot_bundle):
    bot, _db, vision_service, _fb_client, settings = bot_bundle
    vision_service.generate_draft.side_effect = RuntimeError("Vision model crashed")

    msg = make_message(photo=[make_fake_photo_size()])
    await bot.handle_photo(make_update(message=msg), make_context())

    assert bot._active_session is None
    assert "Failed to generate listing draft" in msg._status_msg.edit_text.call_args.args[0]
    # No leftover session dirs or files inside photos_dir
    leftovers = list(settings.photos_dir.rglob("*")) if settings.photos_dir.exists() else []
    assert leftovers == []


@pytest.mark.asyncio
async def test_publish_failure_keeps_session_photos_and_deletes_failure_screenshot(
    bot_bundle,
):
    bot, _db, vision_service, fb_client, settings = bot_bundle

    async def fake_generate(photo_paths: list[str], user_notes: str = "") -> ListingDraft:
        return make_draft(photo_paths=photo_paths)

    vision_service.generate_draft.side_effect = fake_generate

    settings.screenshots_dir.mkdir(parents=True, exist_ok=True)
    screenshot = settings.screenshots_dir / "fb_publish_error_test.png"
    screenshot.write_bytes(b"\x89PNG\r\n\x1a\nfakedata")

    fb_client.publish_listing.return_value = PublishResult(
        success=False,
        error="Form validation failed",
        screenshot_path=str(screenshot),
    )

    msg = make_message(photo=[make_fake_photo_size()])
    await bot.handle_photo(make_update(message=msg), make_context())
    assert bot._active_session is not None
    photo_path = Path(bot._active_session.draft.photo_paths[0])
    session_dir = photo_path.parent
    assert photo_path.is_file()

    q_pub = make_callback_query("action:publish")
    await bot.handle_callback(make_update(callback_query=q_pub), make_context())

    # Photos must be KEPT so user can edit & retry
    assert bot._active_session is not None
    assert photo_path.is_file()
    assert session_dir.is_dir()

    # Failure screenshot must be sent AND deleted afterward
    q_pub.message.reply_photo.assert_awaited_once()
    assert not screenshot.exists()


@pytest.mark.asyncio
async def test_reply_failure_screenshot_deleted_even_if_telegram_send_fails(bot_bundle):
    bot, db, _vision_service, fb_client, settings = bot_bundle

    reply_id = db.create_pending_reply(
        "t_fail", "BuyerX", None, "Desk", "Take $50?", "Can do $80."
    )
    settings.screenshots_dir.mkdir(parents=True, exist_ok=True)
    screenshot = settings.screenshots_dir / "fb_reply_error_test.png"
    screenshot.write_bytes(b"\x89PNG\r\n\x1a\nfakedata")

    fb_client.send_messenger_reply.return_value = PublishResult(
        success=False,
        error="Messenger send button missing",
        screenshot_path=str(screenshot),
    )

    q_app = make_callback_query(f"reply:approve:{reply_id}")
    q_app.message.reply_photo.side_effect = RuntimeError("Telegram upload error")

    await bot.handle_callback(make_update(callback_query=q_app), make_context())

    q_app.message.reply_photo.assert_awaited_once()
    assert not screenshot.exists()


def test_cleanup_path_safety_guard_never_deletes_outside_media_dirs(
    bot_bundle, tmp_path: Path
):
    bot, _db, _vision_service, _fb_client, settings = bot_bundle
    settings.photos_dir.mkdir(parents=True, exist_ok=True)
    settings.screenshots_dir.mkdir(parents=True, exist_ok=True)

    outside_dir = tmp_path / "important_user_files"
    outside_dir.mkdir(parents=True, exist_ok=True)
    outside_photo = outside_dir / "keep_me.jpg"
    outside_photo.write_bytes(b"important-photo")
    outside_screenshot = outside_dir / "keep_me.png"
    outside_screenshot.write_bytes(b"important-screenshot")

    # Attempt cleanup on outside paths and path traversal attempts
    bot._cleanup_session_photos([str(outside_photo), str(settings.photos_dir)])
    bot._cleanup_session_photos([], session_id="../important_user_files")
    bot._cleanup_file(outside_screenshot)
    bot._cleanup_file(settings.screenshots_dir)
    bot._cleanup_file(None)

    assert outside_photo.is_file()
    assert outside_screenshot.is_file()
    assert outside_dir.is_dir()
    assert settings.photos_dir.is_dir()
    assert settings.screenshots_dir.is_dir()


# ----------------------------------------------------------------------
# UX improvements: /draft command & /status auto-sync + hints
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cmd_draft_shows_preview_and_clears_pending_action(bot_bundle):
    bot, _db, _vision_service, _fb_client, _settings = bot_bundle

    # Create an active draft and set a pending edit action
    photo_msg = make_message(photo=[make_fake_photo_size()])
    await bot.handle_photo(make_update(message=photo_msg), make_context())
    assert bot._active_session is not None
    bot._active_session.pending_action = "edit:price"

    draft_msg = make_message(text="/draft")
    await bot.cmd_draft(make_update(message=draft_msg), make_context())

    assert bot._active_session.pending_action is None
    draft_msg.reply_text.assert_awaited_once()
    preview_text = draft_msg.reply_text.call_args.args[0]
    kwargs = draft_msg.reply_text.call_args.kwargs
    assert "Sony WH-1000XM5 Headphones" in preview_text
    assert "$320 AUD" in preview_text
    assert kwargs["parse_mode"] == "HTML"
    assert kwargs["reply_markup"] is not None
    button_callbacks = [
        btn.callback_data
        for row in kwargs["reply_markup"].inline_keyboard
        for btn in row
    ]
    assert "edit:title" in button_callbacks
    assert "action:publish" in button_callbacks


@pytest.mark.asyncio
async def test_cmd_draft_empty_and_unauthorized_rejection(bot_bundle):
    bot, _db, _vision_service, _fb_client, _settings = bot_bundle

    # Unauthorized user is rejected
    unauth_msg = make_message(text="/draft")
    await bot.cmd_draft(
        make_update(user_id=999999, message=unauth_msg), make_context()
    )
    unauth_msg.reply_text.assert_not_awaited()

    # No active draft
    empty_msg = make_message(text="/draft")
    await bot.cmd_draft(make_update(message=empty_msg), make_context())
    empty_msg.reply_text.assert_awaited_once_with(
        "No active listing draft. Send 1–10 photos to start a new one."
    )


@pytest.mark.asyncio
async def test_cmd_status_auto_syncs_when_db_empty_and_shows_hints(bot_bundle):
    bot, db, _vision_service, fb_client, _settings = bot_bundle
    fb_client.check_session.return_value = True
    fb_client.fetch_my_listings.return_value = [
        {
            "title": "Sony A7 IV",
            "price": 2800,
            "listing_url": "https://www.facebook.com/marketplace/item/101010/",
            "currency": "AUD",
            "location": "Sydney, NSW",
        },
        {
            "title": "Peak Design Strap",
            "price": 75,
            "listing_url": "https://www.facebook.com/marketplace/item/202020/",
            "currency": "AUD",
            "location": "Sydney, NSW",
        },
    ]

    # Create an active draft so the /draft hint is also shown
    photo_msg = make_message(photo=[make_fake_photo_size()])
    await bot.handle_photo(make_update(message=photo_msg), make_context())
    assert bot._active_session is not None

    status_msg = make_message(text="/status")
    await bot.cmd_status(make_update(message=status_msg), make_context())

    fb_client.fetch_my_listings.assert_awaited_once()
    assert len(db.list_active_listings()) == 2
    status_text = status_msg.reply_text.call_args.args[0]
    assert "- Facebook session: Logged in" in status_text
    assert "- Active listings: 2" in status_text
    assert "- Pending replies: 0 (run /poll to check inbox)" in status_text
    assert (
        "- Current draft: In progress (Sony WH-1000XM5 Headphones) — use /draft to view"
        in status_text
    )


@pytest.mark.asyncio
async def test_cmd_status_auto_sync_error_does_not_crash_and_skips_when_logged_out(
    bot_bundle,
):
    bot, _db, _vision_service, fb_client, _settings = bot_bundle

    # 1. Transient scrape failure during auto-sync does not crash /status
    fb_client.check_session.return_value = True
    fb_client.fetch_my_listings.side_effect = RuntimeError("Playwright timeout")
    msg1 = make_message(text="/status")
    await bot.cmd_status(make_update(message=msg1), make_context())
    status_text1 = msg1.reply_text.call_args.args[0]
    assert "- Active listings: 0" in status_text1
    assert "- Pending replies: 0 (run /poll to check inbox)" in status_text1

    # 2. When Facebook session is not logged in, skip auto-sync and omit /poll hint
    fb_client.check_session.return_value = False
    fb_client.fetch_my_listings.reset_mock()
    msg2 = make_message(text="/status")
    await bot.cmd_status(make_update(message=msg2), make_context())
    fb_client.fetch_my_listings.assert_not_awaited()
    status_text2 = msg2.reply_text.call_args.args[0]
    assert "- Pending replies: 0\n" in status_text2
    assert "run /poll" not in status_text2


@pytest.mark.asyncio
async def test_help_and_register_handlers_include_draft(bot_bundle):
    from telegram.ext import CommandHandler

    bot, _db, _vision_service, _fb_client, _settings = bot_bundle

    help_msg = make_message(text="/help")
    await bot.cmd_help(make_update(message=help_msg), make_context())
    help_text = help_msg.reply_text.call_args.args[0]
    assert "/draft - View and resume your current listing draft" in help_text

    added: list[object] = []
    fake_app = SimpleNamespace(add_handler=added.append)
    bot.register_handlers(fake_app)  # type: ignore[arg-type]

    registered_cmds: dict[str, object] = {}
    for handler in added:
        if isinstance(handler, CommandHandler):
            for cmd in handler.commands:
                registered_cmds[cmd] = handler.callback

    assert "draft" in registered_cmds
    assert registered_cmds["draft"] == bot.cmd_draft


def test_extract_marketplace_url_supports_facebook_share_links():
    share_url = "https://www.facebook.com/share/1AbCdEfGhI/?mibextid=wwXIfr"
    assert extract_marketplace_url(share_url) == share_url
    assert (
        extract_marketplace_url(f"Check this out: {share_url}.")
        == share_url
    )
    assert (
        extract_marketplace_url("https://m.facebook.com/share/1AbCdEfGhI/")
        == "https://m.facebook.com/share/1AbCdEfGhI/"
    )
    assert (
        extract_marketplace_url("https://fb.com/share/p/1AbCdEfG/")
        == "https://fb.com/share/p/1AbCdEfG/"
    )
    assert (
        extract_marketplace_url("Deal here: (https://fb.me/1AbCdEfGhI)")
        == "https://fb.me/1AbCdEfGhI"
    )
    assert extract_marketplace_url("https://www.facebook.com/share/") is None
    assert extract_marketplace_url("https://fb.me/") is None


@pytest.mark.asyncio
async def test_deal_command_and_direct_share_url_support(bot_bundle):
    bot, _db, vision_service, fb_client, _settings = bot_bundle
    share_url = "https://www.facebook.com/share/1AbCdEfGhI/?mibextid=wwXIfr"

    # 1. Direct mobile share link in chat triggers deal check
    direct_msg = make_message(text=f"Is this a good deal? {share_url}")
    await bot.handle_text(make_update(message=direct_msg), make_context())
    fb_client.fetch_marketplace_listing.assert_awaited_once_with(share_url)
    vision_service.evaluate_marketplace_deal.assert_awaited_once()
    assert "🟢 Great Deal" in direct_msg._status_msg.edit_text.call_args.args[0]

    # 2. /deal <share_url> triggers deal check
    fb_client.fetch_marketplace_listing.reset_mock()
    vision_service.evaluate_marketplace_deal.reset_mock()
    cmd_msg = make_message(text=f"/deal {share_url}")
    await bot.cmd_deal(make_update(message=cmd_msg), make_context(args=[share_url]))
    fb_client.fetch_marketplace_listing.assert_awaited_once_with(share_url)
    vision_service.evaluate_marketplace_deal.assert_awaited_once()
    assert "🟢 Great Deal" in cmd_msg._status_msg.edit_text.call_args.args[0]


# ----------------------------------------------------------------------
# Welcome message: /start, unrecognized text, unknown commands & media
# ----------------------------------------------------------------------


EXPECTED_WELCOME_TEXT = (
    "Welcome to MeoBoo Facebook Marketplace Bot\n\n"
    "You can start sending 1-10 photos, and I can help you prepare a Marketplace "
    "post for you to review and publish on your Facebook Marketplace profile.\n\n"
    "I can also do more than this, to know more of what I can help with, type /help\n\n"
    "Have fun!"
)


@pytest.mark.asyncio
async def test_cmd_start_returns_welcome_message(bot_bundle):
    bot, _db, _vision_service, _fb_client, _settings = bot_bundle

    assert WELCOME_MESSAGE == EXPECTED_WELCOME_TEXT

    msg = make_message(text="/start")
    await bot.cmd_start(make_update(message=msg), make_context())
    msg.reply_text.assert_awaited_once_with(WELCOME_MESSAGE)


@pytest.mark.asyncio
async def test_unrecognized_plain_text_returns_welcome_message(bot_bundle):
    bot, _db, vision_service, fb_client, _settings = bot_bundle

    msg = make_message(text="Hi")
    await bot.handle_text(make_update(message=msg), make_context())

    msg.reply_text.assert_awaited_once_with(WELCOME_MESSAGE)
    fb_client.fetch_marketplace_listing.assert_not_awaited()
    vision_service.evaluate_marketplace_deal.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_unknown_authorized_and_unauthorized(bot_bundle):
    bot, _db, _vision_service, _fb_client, _settings = bot_bundle

    # Authorized unknown /command
    cmd_msg = make_message(text="/foobar")
    await bot.handle_unknown(make_update(message=cmd_msg), make_context())
    cmd_msg.reply_text.assert_awaited_once_with(WELCOME_MESSAGE)

    # Authorized non-photo / non-text message (e.g. sticker or voice)
    other_msg = make_message(text=None, photo=[])
    await bot.handle_unknown(make_update(message=other_msg), make_context())
    other_msg.reply_text.assert_awaited_once_with(WELCOME_MESSAGE)

    # Unauthorized unknown /command -> ignored
    unauth_cmd = make_message(text="/foobar")
    await bot.handle_unknown(
        make_update(user_id=999999, message=unauth_cmd), make_context()
    )
    unauth_cmd.reply_text.assert_not_awaited()

    # Unauthorized non-photo / non-text message -> ignored
    unauth_other = make_message(text=None, photo=[])
    await bot.handle_unknown(
        make_update(user_id=999999, message=unauth_other), make_context()
    )
    unauth_other.reply_text.assert_not_awaited()


def test_register_handlers_registers_unknown_handler_last_with_expected_filters(
    bot_bundle,
):
    from telegram import Chat, Message, MessageEntity, Sticker, Update, User
    from telegram.ext import CommandHandler, MessageHandler

    bot, _db, _vision_service, _fb_client, _settings = bot_bundle
    added: list[object] = []
    fake_app = SimpleNamespace(add_handler=added.append)
    bot.register_handlers(fake_app)  # type: ignore[arg-type]

    # handle_unknown must be registered after all CommandHandlers and PHOTO/TEXT handlers
    last_handler = added[-1]
    assert isinstance(last_handler, MessageHandler)
    assert last_handler.callback == bot.handle_unknown
    for earlier in added[:-1]:
        if isinstance(earlier, CommandHandler):
            assert earlier.callback != bot.handle_unknown

    chat = Chat(id=1001, type="private")
    user = User(id=123456, first_name="Test", is_bot=False)
    now = datetime.now(timezone.utc)

    # Unknown /command matches handle_unknown filter
    unknown_cmd_update = Update(
        update_id=1,
        message=Message(
            message_id=1,
            date=now,
            chat=chat,
            from_user=user,
            text="/unknowncmd",
            entities=(MessageEntity(type="bot_command", offset=0, length=11),),
        ),
    )
    assert last_handler.check_update(unknown_cmd_update)

    # Non-photo / non-text message (sticker) matches handle_unknown filter
    sticker_update = Update(
        update_id=2,
        message=Message(
            message_id=2,
            date=now,
            chat=chat,
            from_user=user,
            sticker=Sticker(
                file_id="st1",
                file_unique_id="stu1",
                width=512,
                height=512,
                is_animated=False,
                is_video=False,
                type="regular",
            ),
        ),
    )
    assert last_handler.check_update(sticker_update)

    # Plain text does NOT match handle_unknown filter (handled by handle_text)
    plain_text_update = Update(
        update_id=3,
        message=Message(
            message_id=3,
            date=now,
            chat=chat,
            from_user=user,
            text="Hi",
        ),
    )
    assert not last_handler.check_update(plain_text_update)


# ----------------------------------------------------------------------
# Pending-reply sync & poll_once timeout resilience
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_inbox_pending_recovers_recorded_messages_without_llm_or_sending(
    bot_bundle,
):
    bot, db, vision_service, fb_client, settings = bot_bundle
    watcher = bot.watcher
    assert watcher is not None

    listing_id = db.create_listing(make_draft(title="IKEA Markus Chair", price=140), None)

    # Simulate the exact failure state from a previously timed-out poll:
    # buyer & inbound message recorded, but 0 pending replies created.
    db.upsert_buyer("t_orphan", "Alice", listing_id=listing_id, listing_title="IKEA Markus Chair")
    db.record_message(
        "t_orphan",
        "Alice",
        "inbound",
        "Hi, is this still available?",
        external_id="ext_orphan",
        listing_id=listing_id,
        listing_title="IKEA Markus Chair",
    )
    assert db.list_pending_replies() == []

    fb_client.poll_marketplace_messages.return_value = [
        IncomingMessage(
            thread_id="t_orphan",
            buyer_name="Alice",
            listing_title="IKEA Markus Chair",
            message_text="Hi, is this still available?",
            message_id="ext_orphan",
        ),
        IncomingMessage(
            thread_id="t_new",
            buyer_name="Bob",
            listing_title="IKEA Markus Chair",
            message_text="Would you take $100 cash today?",
            message_id="ext_new",
        ),
    ]

    added = await watcher.sync_inbox_pending()
    assert added == 2

    # Must NEVER call LLM or auto-send Messenger replies
    vision_service.classify_and_draft_reply.assert_not_awaited()
    fb_client.send_messenger_reply.assert_not_awaited()

    pending = db.list_pending_replies()
    assert len(pending) == 2
    by_thread = {p.thread_id: p for p in pending}

    assert by_thread["t_orphan"].listing_id == listing_id
    assert "still available" in by_thread["t_orphan"].suggested_reply
    assert settings.default_location in by_thread["t_orphan"].suggested_reply

    assert by_thread["t_new"].listing_id == listing_id
    assert "thanks for your message" in by_thread["t_new"].suggested_reply.lower()

    # Second call is idempotent: no duplicate pending replies
    added_again = await watcher.sync_inbox_pending()
    assert added_again == 0
    assert len(db.list_pending_replies()) == 2


@pytest.mark.asyncio
async def test_poll_once_falls_back_cleanly_on_classify_timeout(bot_bundle):
    bot, db, vision_service, fb_client, _settings = bot_bundle
    watcher = bot.watcher
    notify = bot._test_notify_mock
    assert watcher is not None

    async def slow_classify(msg, listing):
        if msg.thread_id == "t_slow":
            await asyncio.sleep(5.0)
        return ReplyClassification(
            intent="offer",
            is_simple_availability=False,
            suggested_reply="Thanks, I can do $130.",
            confidence=0.9,
        )

    vision_service.classify_and_draft_reply.side_effect = slow_classify
    fb_client.poll_marketplace_messages.return_value = [
        IncomingMessage(
            thread_id="t_slow",
            buyer_name="Charlie",
            listing_title="Desk Lamp",
            message_text="Hi, is this still available?",
            message_id="ext_slow",
        ),
        IncomingMessage(
            thread_id="t_fast",
            buyer_name="Dana",
            listing_title="Desk Lamp",
            message_text="Would you take $110?",
            message_id="ext_fast",
        ),
    ]

    processed = await watcher.poll_once(classify_timeout_sec=0.05)
    assert processed == 2

    # Timed-out message must NOT auto-send; both messages must be queued & notified
    fb_client.send_messenger_reply.assert_not_awaited()
    pending = db.list_pending_replies()
    assert len(pending) == 2
    assert {p.buyer_name for p in pending} == {"Charlie", "Dana"}
    assert notify.await_count == 2
    for call in notify.call_args_list:
        assert call.kwargs["reply_markup"] is not None


@pytest.mark.asyncio
async def test_cmd_status_and_chats_auto_sync_pending_replies_when_empty(bot_bundle):
    bot, db, vision_service, fb_client, _settings = bot_bundle
    fb_client.check_session.return_value = True
    db.create_listing(make_draft(title="Standing Desk", price=280), None)

    fb_client.poll_marketplace_messages.return_value = [
        IncomingMessage(
            thread_id="t_sync_1",
            buyer_name="Grace",
            listing_title="Standing Desk",
            message_text="Is this still available?",
            message_id="ext_sync_1",
        ),
        IncomingMessage(
            thread_id="t_sync_2",
            buyer_name="Henry",
            listing_title="Standing Desk",
            message_text="Can I pick it up Saturday?",
            message_id="ext_sync_2",
        ),
    ]

    # /status auto-syncs pending replies when DB has 0 pending
    status_msg = make_message(text="/status")
    await bot.cmd_status(make_update(message=status_msg), make_context())

    status_text = status_msg.reply_text.call_args.args[0]
    assert "- Pending replies: 2\n" in status_text
    assert "run /poll" not in status_text
    vision_service.classify_and_draft_reply.assert_not_awaited()
    fb_client.send_messenger_reply.assert_not_awaited()

    # Clear pending replies and verify /chats also auto-syncs when pending is empty
    for p in db.list_pending_replies():
        db.update_pending_reply(p.id, "ignored")
    assert db.list_pending_replies() == []

    chats_msg = make_message(text="/chats")
    await bot.cmd_inquiries(make_update(message=chats_msg), make_context())
    chats_text = chats_msg.reply_text.call_args.args[0]
    assert "Grace" in chats_text
    assert "Henry" in chats_text
    assert "Pending Replies (2)" in chats_text

    # Verify /chats handles FacebookAuthError during auto-sync gracefully
    for p in db.list_pending_replies():
        db.update_pending_reply(p.id, "ignored")
    fb_client.poll_marketplace_messages.side_effect = FacebookAuthError("session expired")
    chats_err_msg = make_message(text="/chats")
    await bot.cmd_inquiries(make_update(message=chats_err_msg), make_context())
    assert "Grace" in chats_err_msg.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_cmd_poll_zero_new_messages_mentions_pending_replies(bot_bundle):
    bot, db, _vision_service, fb_client, _settings = bot_bundle
    fb_client.poll_marketplace_messages.return_value = []

    # When 0 new messages and 0 pending replies -> standard processed 0 message
    msg_empty = make_message(text="/poll")
    await bot.cmd_poll(make_update(message=msg_empty), make_context())
    msg_empty._status_msg.edit_text.assert_awaited_once_with(
        "Poll complete. Processed 0 new message(s)."
    )

    # Seed 2 pending replies in DB
    for idx in (1, 2):
        db.create_pending_reply(
            thread_id=f"thread_pend_{idx}",
            buyer_name=f"Buyer {idx}",
            listing_id=None,
            listing_title="Standing Desk",
            buyer_message="Is this still available?",
            suggested_reply="Yes, still available!",
        )

    # When 0 new messages and 2 pending replies -> helpful pending-replies message
    msg_pending = make_message(text="/poll")
    await bot.cmd_poll(make_update(message=msg_pending), make_context())
    msg_pending._status_msg.edit_text.assert_awaited_once_with(
        "Poll complete. No new messages since last check (2 pending replies awaiting action — use /chats)."
    )







