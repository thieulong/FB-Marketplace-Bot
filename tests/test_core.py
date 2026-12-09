"""Unit tests for core config, models, SQLite database, and VisionPricingService."""

from __future__ import annotations

import base64
import io
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from fb_bot.config import Settings
from fb_bot.db import Database
from fb_bot.llm_search import (
    VisionPricingService,
    _SYSTEM_PROMPT_REFINE_DRAFT,
    _SYSTEM_PROMPT_VISION,
    _ensure_listing_footer,
    _extract_json_object,
    apply_markup,
    encode_photo_to_data_url,
    normalize_condition,
    sync_pickup_location,
)
from fb_bot.models import (
    DealAnalysis,
    IncomingMessage,
    ListingCondition,
    ListingDraft,
    ListingRecord,
    PendingReplyRecord,
    PublishResult,
    ReplyClassification,
    ResponderMode,
    ScrapedListing,
)


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = dict(
        telegram_bot_token="123456:TEST_TOKEN",
        allowed_telegram_user_id=987654321,
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "bot.db",
        fb_profile_dir=tmp_path / "data" / "fb_profile",
        photos_dir=tmp_path / "data" / "photos",
        screenshots_dir=tmp_path / "data" / "screenshots",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _create_test_image(path: Path, size: tuple[int, int] = (2000, 1500)) -> str:
    img = Image.new("RGB", size, color=(40, 120, 200))
    img.save(path, format="PNG")
    return str(path)


def _mock_openai_response(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(payload)),
            )
        ]
    )


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------


def test_settings_from_env_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in [
        "OLLAMA_BASE_URL",
        "OLLAMA_MODEL",
        "SEARCH_PROVIDER",
        "TAVILY_API_KEY",
        "BRAVE_API_KEY",
        "CURRENCY",
        "PRICE_MARKUP_PCT",
        "DEFAULT_LOCATION",
        "DATA_DIR",
        "DB_PATH",
        "FB_PROFILE_DIR",
        "PHOTOS_DIR",
        "SCREENSHOTS_DIR",
        "FB_HEADLESS",
        "MESSENGER_POLL_INTERVAL_SEC",
        "RESPONDER_MODE",
        "DAILY_SUMMARY_HOUR",
    ]:
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bot-token-abc")
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_ID", "424242")

    empty_env = tmp_path / ".env.empty"
    empty_env.write_text("", encoding="utf-8")
    settings = Settings.from_env(env_file=empty_env)

    assert settings.telegram_bot_token == "bot-token-abc"
    assert settings.allowed_telegram_user_id == 424242
    assert settings.ollama_base_url == "http://127.0.0.1:11435/v1"
    assert settings.ollama_model == "qwen3.5:35b-a3b"
    assert settings.search_provider == "duckduckgo"
    assert settings.currency == "AUD"
    assert settings.price_markup_pct == 10.0
    assert settings.default_location == "Sydney, NSW"
    assert settings.db_path == Path("data/bot.db")
    assert settings.fb_headless is True
    assert settings.messenger_poll_interval_sec == 3600
    assert settings.responder_mode == "semi_auto"
    assert settings.daily_summary_hour == 9


def test_settings_from_env_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bot-token-xyz")
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_ID", "111222")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen4:35b-a3b")
    monkeypatch.setenv("SEARCH_PROVIDER", "tavily")
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-secret")
    monkeypatch.setenv("PRICE_MARKUP_PCT", "15")
    monkeypatch.setenv("DEFAULT_LOCATION", "Melbourne, VIC")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "custom_data"))
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.setenv("FB_HEADLESS", "false")
    monkeypatch.setenv("RESPONDER_MODE", "approval")
    monkeypatch.setenv("DAILY_SUMMARY_HOUR", "8")

    empty_env = tmp_path / ".env.empty"
    empty_env.write_text("", encoding="utf-8")
    settings = Settings.from_env(env_file=empty_env)

    assert settings.ollama_model == "qwen4:35b-a3b"
    assert settings.search_provider == "tavily"
    assert settings.tavily_api_key == "tvly-secret"
    assert settings.price_markup_pct == 15.0
    assert settings.default_location == "Melbourne, VIC"
    assert settings.db_path == tmp_path / "custom_data" / "bot.db"
    assert settings.fb_headless is False
    assert settings.responder_mode == "approval"
    assert settings.daily_summary_hour == 8


def test_settings_from_env_validation_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    empty_env = tmp_path / ".env.empty"
    empty_env.write_text("", encoding="utf-8")

    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_ID", "123")
    with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN"):
        Settings.from_env(env_file=empty_env)

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "ok")
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_ID", "not-an-int")
    with pytest.raises(ValueError, match="ALLOWED_TELEGRAM_USER_ID"):
        Settings.from_env(env_file=empty_env)

    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_ID", "123")
    monkeypatch.setenv("SEARCH_PROVIDER", "invalid_engine")
    with pytest.raises(ValueError, match="search_provider"):
        Settings.from_env(env_file=empty_env)


# ---------------------------------------------------------------------------
# Models tests
# ---------------------------------------------------------------------------


def test_models_enums_and_defaults() -> None:
    assert [c.value for c in ListingCondition] == [
        "New",
        "Used - Like New",
        "Used - Good",
        "Used - Fair",
    ]
    assert ResponderMode.SEMI_AUTO.value == "semi_auto"
    assert ResponderMode.APPROVAL.value == "approval"
    assert ResponderMode.DRY_RUN.value == "dry_run"

    draft = ListingDraft(
        title="Sony WH-1000XM5",
        price=330,
        category="Electronics",
        condition=ListingCondition.USED_LIKE_NEW.value,
        description="- Great condition",
        location="Sydney, NSW",
        photo_paths=["a.jpg"],
    )
    assert draft.currency == "AUD"
    assert draft.used_web_search is False
    assert draft.estimated_market_price is None

    res = PublishResult(success=True, listing_url="https://facebook.com/marketplace/item/123")
    assert res.error is None


# ---------------------------------------------------------------------------
# Database tests
# ---------------------------------------------------------------------------


def test_database_init_and_phase2_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "bot.db"
    db = Database(db_path)
    db.init_db()

    with sqlite3.connect(db_path) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

    assert {"listings", "settings", "buyers", "messages", "pending_replies"}.issubset(tables)


def test_database_crud_and_settings(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    db.init_db()

    draft1 = ListingDraft(
        title="Dyson V11 Vacuum",
        price=385,
        currency="AUD",
        category="Appliances",
        condition="Used - Good",
        description="- Works great\n- Includes charger",
        location="Sydney, NSW",
        photo_paths=["/tmp/p1.jpg", "/tmp/p2.jpg"],
    )
    draft2 = ListingDraft(
        title="IKEA Markus Chair",
        price=140,
        currency="AUD",
        category="Furniture",
        condition="Used - Like New",
        description="- Clean mesh back",
        location="Sydney, NSW",
        photo_paths=["/tmp/p3.jpg"],
    )

    id1 = db.create_listing(draft1, listing_url="https://facebook.com/marketplace/item/1")
    id2 = db.create_listing(draft2, listing_url="https://facebook.com/marketplace/item/2")

    rec1 = db.get_listing(id1)
    assert isinstance(rec1, ListingRecord)
    assert rec1.title == "Dyson V11 Vacuum"
    assert rec1.price == 385
    assert rec1.photo_paths == ["/tmp/p1.jpg", "/tmp/p2.jpg"]
    assert rec1.status == "active"
    assert rec1.sold_at is None

    active = db.list_active_listings()
    assert {r.id for r in active} == {id1, id2}

    assert db.mark_listing_sold(id1) is True
    sold_rec = db.get_listing(id1)
    assert sold_rec is not None
    assert sold_rec.status == "sold"
    assert sold_rec.sold_at is not None

    active_after = db.list_active_listings()
    assert [r.id for r in active_after] == [id2]

    assert db.update_listing_status(id2, "paused") is True
    assert db.get_listing(id2).status == "paused"  # type: ignore[union-attr]
    assert db.mark_listing_sold(99999) is False
    assert db.update_listing_status(99999, "active") is False
    assert db.get_listing(99999) is None

    # Settings key/value
    assert db.get_setting("responder_mode", "semi_auto") == "semi_auto"
    db.set_setting("responder_mode", "approval")
    assert db.get_setting("responder_mode") == "approval"
    db.set_setting("responder_mode", "dry_run")
    assert db.get_setting("responder_mode") == "dry_run"


# ---------------------------------------------------------------------------
# Pricing & image helper tests
# ---------------------------------------------------------------------------


def test_apply_markup_rounding() -> None:
    assert apply_markup(100, 10.0) == 110
    assert apply_markup(148, 10.0) == 165  # 162.8 -> 165
    assert apply_markup(200, 10.0) == 220
    assert apply_markup(50, 10.0) == 55
    assert apply_markup(10, 10.0) == 11  # < $20 rounds to nearest $1
    assert apply_markup(0, 10.0) == 0


def test_normalize_condition_and_json_extract() -> None:
    assert normalize_condition("used - like new") == "Used - Like New"
    assert normalize_condition("Mint condition") == "Used - Like New"
    assert normalize_condition("Brand new sealed") == "New"
    assert normalize_condition("unknown") == "Used - Good"

    raw = '<think>some reasoning</think>\n```json\n{"title": "Test", "price": 50}\n```'
    assert _extract_json_object(raw) == {"title": "Test", "price": 50}


def test_encode_photo_resizes_to_max_dim(tmp_path: Path) -> None:
    img_path = _create_test_image(tmp_path / "big.png", size=(2400, 1200))
    data_url = encode_photo_to_data_url(img_path, max_dim=1024)
    assert data_url.startswith("data:image/jpeg;base64,")
    raw_bytes = base64.b64decode(data_url.split(",", 1)[1])
    with Image.open(io.BytesIO(raw_bytes)) as decoded:
        assert max(decoded.size) <= 1024
        assert decoded.format == "JPEG"


# ---------------------------------------------------------------------------
# VisionPricingService tests (confident vs uncertain conditional web search)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_draft_confident_skips_web_search(tmp_path: Path) -> None:
    photo = _create_test_image(tmp_path / "item.png", size=(800, 600))
    settings = _make_settings(tmp_path, price_markup_pct=10.0)

    mock_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    return_value=_mock_openai_response(
                        {
                            "title": "Apple AirPods Pro 2nd Gen",
                            "estimated_market_price_aud": 200,
                            "price_confident": True,
                            "search_query": None,
                            "category": "Electronics",
                            "condition": "Used - Like New",
                            "description": "- USB-C charging case\n- Barely used\n- Pickup Sydney",
                            "pricing_notes": "Typical AUD secondhand market value is ~$200.",
                        }
                    )
                )
            )
        )
    )

    service = VisionPricingService(settings, client=mock_client)  # type: ignore[arg-type]
    service._web_search = AsyncMock(return_value=[])  # type: ignore[method-assign]

    draft = await service.generate_draft([photo], user_notes="Bought 3 months ago")

    assert draft.title == "Apple AirPods Pro 2nd Gen"
    assert draft.estimated_market_price == 200
    assert draft.price == 220  # 200 * 1.10 = 220
    assert draft.currency == "AUD"
    assert draft.condition == "Used - Like New"
    assert draft.used_web_search is False
    assert service._web_search.await_count == 0
    assert mock_client.chat.completions.create.await_count == 1


@pytest.mark.asyncio
async def test_generate_draft_uncertain_triggers_web_search(tmp_path: Path) -> None:
    photo = _create_test_image(tmp_path / "vintage.png", size=(800, 600))
    settings = _make_settings(tmp_path, price_markup_pct=10.0)

    first_resp = _mock_openai_response(
        {
            "title": "Technics SL-1200MK2 Turntable",
            "estimated_market_price_aud": None,
            "price_confident": False,
            "search_query": "Technics SL-1200MK2 used price Australia AUD",
            "category": "Musical Instruments",
            "condition": "Used - Good",
            "description": "- Classic direct-drive turntable\n- Tested working",
            "pricing_notes": "Need current AU market comps.",
        }
    )
    second_resp = _mock_openai_response(
        {
            "estimated_market_price_aud": 900,
            "pricing_notes": "AU Gumtree/eBay sold listings average ~$900 AUD.",
        }
    )

    mock_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(side_effect=[first_resp, second_resp])
            )
        )
    )

    service = VisionPricingService(settings, client=mock_client)  # type: ignore[arg-type]
    service._web_search = AsyncMock(  # type: ignore[method-assign]
        return_value=[
            {
                "title": "Technics SL-1200MK2 Gumtree AU",
                "snippet": "Selling for $900 AUD in Sydney",
                "url": "https://example.com/1",
            }
        ]
    )

    draft = await service.generate_draft([photo])

    assert draft.used_web_search is True
    assert draft.estimated_market_price == 900
    assert draft.price == 990  # 900 * 1.10 = 990
    assert "900" in draft.pricing_notes
    service._web_search.assert_awaited_once_with("Technics SL-1200MK2 used price Australia AUD")
    assert mock_client.chat.completions.create.await_count == 2


@pytest.mark.asyncio
async def test_generate_draft_caps_photos_at_10(tmp_path: Path) -> None:
    photos = [_create_test_image(tmp_path / f"img_{i}.png", size=(300, 300)) for i in range(12)]
    settings = _make_settings(tmp_path)

    mock_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    return_value=_mock_openai_response(
                        {
                            "title": "Bundle of Books",
                            "estimated_market_price_aud": 40,
                            "price_confident": True,
                            "search_query": None,
                            "category": "Home Goods",
                            "condition": "Used - Good",
                            "description": "- 12 hardcover books",
                            "pricing_notes": "Estimated $40 AUD.",
                        }
                    )
                )
            )
        )
    )

    service = VisionPricingService(settings, client=mock_client)  # type: ignore[arg-type]
    draft = await service.generate_draft(photos)

    assert len(draft.photo_paths) == 10
    sent_messages = mock_client.chat.completions.create.call_args.kwargs["messages"]
    image_blocks = [b for b in sent_messages[1]["content"] if b.get("type") == "image_url"]
    assert len(image_blocks) == 10


@pytest.mark.asyncio
async def test_refine_draft_updates_fields(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    original = ListingDraft(
        title="Sony WH-1000XM5",
        price=330,
        currency="AUD",
        category="Electronics",
        condition="Used - Like New",
        description="- Great ANC headphones",
        location="Sydney, NSW",
        photo_paths=["/tmp/p1.jpg"],
        user_notes="With box",
        used_web_search=True,
        pricing_notes="Based on comps",
        estimated_market_price=300,
    )

    mock_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    return_value=_mock_openai_response(
                        {
                            "title": "Sony WH-1000XM5 Wireless Headphones (Black)",
                            "price": 300,
                            "category": "Electronics",
                            "condition": "Used - Like New",
                            "description": "- Great ANC headphones\n- Cash on pickup in Parramatta",
                            "location": "Parramatta, NSW",
                            "pricing_notes": "Lowered per seller request.",
                        }
                    )
                )
            )
        )
    )

    service = VisionPricingService(settings, client=mock_client)  # type: ignore[arg-type]
    refined = await service.refine_draft(original, "Drop price to $300 and change pickup to Parramatta")

    assert refined.price == 300
    assert refined.location == "Parramatta, NSW"
    assert "Parramatta" in refined.description
    assert refined.photo_paths == ["/tmp/p1.jpg"]
    assert refined.used_web_search is True
    assert refined.currency == "AUD"


# ---------------------------------------------------------------------------
# Phase 2: Database & Reply Classification tests
# ---------------------------------------------------------------------------


def test_phase2_database_buyers_messages_and_deduplication(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    db.init_db()

    draft = ListingDraft(
        title="Sony WH-1000XM5 Headphones",
        price=330,
        currency="AUD",
        category="Electronics",
        condition="Used - Like New",
        description="- Mint condition",
        location="Sydney, NSW",
        photo_paths=["/tmp/p1.jpg"],
    )
    listing_id = db.create_listing(draft, listing_url="https://facebook.com/marketplace/item/42")

    # find_listing_by_title: case-insensitive exact and substring
    assert db.find_listing_by_title("sony wh-1000xm5 headphones").id == listing_id  # type: ignore[union-attr]
    assert db.find_listing_by_title("Sony WH-1000XM5").id == listing_id  # type: ignore[union-attr]
    assert db.find_listing_by_title("Nonexistent Item") is None

    # upsert_buyer
    buyer_id = db.upsert_buyer("thread_100", "Alex Smith", listing_id=listing_id, listing_title=draft.title)
    same_buyer_id = db.upsert_buyer("thread_100", "Alex Smith", listing_id=listing_id, listing_title=draft.title)
    assert buyer_id == same_buyer_id

    # record_message idempotency
    assert db.record_message(
        thread_id="thread_100",
        buyer_name="Alex Smith",
        direction="inbound",
        body="Hi, is this still available?",
        external_id="ext_1",
        listing_id=listing_id,
        listing_title=draft.title,
    ) is True

    # Duplicate external_id -> False
    assert db.record_message(
        thread_id="thread_100",
        buyer_name="Alex Smith",
        direction="inbound",
        body="Different text same ext id",
        external_id="ext_1",
        listing_id=listing_id,
        listing_title=draft.title,
    ) is False

    # Identical last inbound message without external_id -> False
    assert db.record_message(
        thread_id="thread_100",
        buyer_name="Alex Smith",
        direction="inbound",
        body="Hi, is this still available?",
        external_id=None,
        listing_id=listing_id,
        listing_title=draft.title,
    ) is False

    # New inbound message -> True
    assert db.record_message(
        thread_id="thread_100",
        buyer_name="Alex Smith",
        direction="inbound",
        body="Would you take $300?",
        external_id="ext_2",
        listing_id=listing_id,
        listing_title=draft.title,
    ) is True

    # Outbound reply -> True
    assert db.record_message(
        thread_id="thread_100",
        buyer_name="Alex Smith",
        direction="outbound",
        body="I can do $310 cash on pickup.",
        listing_id=listing_id,
        listing_title=draft.title,
    ) is True

    # Inquiries list & unsold summary
    inquiries = db.list_buyers_and_inquiries(listing_id=listing_id)
    assert len(inquiries) == 1
    assert inquiries[0]["buyer_name"] == "Alex Smith"
    assert inquiries[0]["message_count"] == 3
    assert "310" in inquiries[0]["last_message"]

    summary = db.get_unsold_summary()
    assert len(summary) == 1
    assert summary[0]["id"] == listing_id
    assert summary[0]["days_unsold"] >= 0
    assert summary[0]["inquiry_count"] == 1

    # Sold listing excluded from find_listing_by_title and unsold summary
    db.mark_listing_sold(listing_id)
    assert db.find_listing_by_title("Sony WH-1000XM5 Headphones") is None
    assert db.get_unsold_summary() == []


def test_phase2_database_pending_replies_crud(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    db.init_db()

    reply_id = db.create_pending_reply(
        thread_id="thread_200",
        buyer_name="Jordan Lee",
        listing_id=None,
        listing_title="Dyson V11",
        buyer_message="Can you do $300 today?",
        suggested_reply="Hi Jordan, I could meet at $350 for pickup today.",
    )

    rec = db.get_pending_reply(reply_id)
    assert isinstance(rec, PendingReplyRecord)
    assert rec.thread_id == "thread_200"
    assert rec.status == "pending"
    assert "350" in rec.suggested_reply

    pending = db.list_pending_replies()
    assert [p.id for p in pending] == [reply_id]

    assert db.update_pending_reply(reply_id, "sent", suggested_reply="Sure, $340 works!") is True
    updated = db.get_pending_reply(reply_id)
    assert updated is not None
    assert updated.status == "sent"
    assert updated.suggested_reply == "Sure, $340 works!"
    assert db.list_pending_replies() == []
    assert db.update_pending_reply(99999, "ignored") is False


@pytest.mark.asyncio
async def test_classify_and_draft_reply_deterministic_availability(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, default_location="Sydney, NSW")
    mock_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock())
        )
    )
    service = VisionPricingService(settings, client=mock_client)  # type: ignore[arg-type]

    listing = ListingRecord(
        id=1,
        title="IKEA Desk",
        price=110,
        currency="AUD",
        category="Furniture",
        condition="Used - Good",
        description="- Solid desk",
        location="Chatswood, NSW",
        photo_paths=[],
        status="active",
        created_at="2026-12-01T00:00:00+00:00",
    )
    msg = IncomingMessage(
        thread_id="t1",
        buyer_name="Sam Taylor",
        listing_title="IKEA Desk",
        message_text="Hi, is this still available?",
    )

    result = await service.classify_and_draft_reply(msg, listing=listing)
    assert isinstance(result, ReplyClassification)
    assert result.intent == "availability"
    assert result.is_simple_availability is True
    assert "Chatswood, NSW" in result.suggested_reply
    assert "Sam" in result.suggested_reply
    assert mock_client.chat.completions.create.await_count == 0


@pytest.mark.asyncio
async def test_classify_and_draft_reply_offer_calls_llm(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, default_location="Sydney, NSW")
    mock_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    return_value=_mock_openai_response(
                        {
                            "intent": "offer",
                            "is_simple_availability": False,
                            "suggested_reply": "Hi Pat, thanks for the offer! Best I can do is $300 cash on pickup in Sydney.",
                            "confidence": 0.92,
                        }
                    )
                )
            )
        )
    )
    service = VisionPricingService(settings, client=mock_client)  # type: ignore[arg-type]

    msg = IncomingMessage(
        thread_id="t2",
        buyer_name="Pat",
        listing_title="Sony WH-1000XM5",
        message_text="Is this still available? Would you take $250?",
    )

    result = await service.classify_and_draft_reply(msg, listing=None)
    assert result.intent == "offer"
    assert result.is_simple_availability is False
    assert "$300" in result.suggested_reply
    assert result.confidence == pytest.approx(0.92)
    assert mock_client.chat.completions.create.await_count == 1


# ---------------------------------------------------------------------------
# Deal Checker: Models & VisionPricingService.evaluate_marketplace_deal tests
# ---------------------------------------------------------------------------


def test_deal_models_defaults() -> None:
    scraped = ScrapedListing(url="https://www.facebook.com/marketplace/item/12345")
    assert scraped.title == ""
    assert scraped.asking_price is None
    assert scraped.image_urls == []
    assert scraped.error is None

    analysis = DealAnalysis(
        url="https://www.facebook.com/marketplace/item/12345",
        item_name="Sony WH-1000XM5",
    )
    assert analysis.currency == "AUD"
    assert analysis.verdict == "Uncertain"
    assert analysis.original_retail_price == "Unknown"
    assert analysis.used_market_range == "Unknown"
    assert analysis.suggested_offer is None
    assert analysis.cool_features == []
    assert analysis.cheaper_sources == []
    assert analysis.used_web_search is True
    assert analysis.sources == []


@pytest.mark.asyncio
async def test_evaluate_marketplace_deal_great_deal(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    mock_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    return_value=_mock_openai_response(
                        {
                            "item_name": "Sony WH-1000XM5 Wireless Headphones",
                            "verdict": "Great Deal",
                            "original_retail_price": "$549 AUD",
                            "used_market_range": "$280-$340 AUD",
                            "suggested_offer": 210,
                            "reasoning": "- Asking $220 is ~$60-$120 below typical AU used prices.\n- Retails around $549 AUD at JB Hi-Fi.\n- Great value if ANC and battery hold up.",
                            "cool_features": [
                                "Industry-leading active noise cancellation",
                                "30-hour battery life with multipoint Bluetooth",
                            ],
                            "cheaper_sources": [],
                        }
                    )
                )
            )
        )
    )
    service = VisionPricingService(settings, client=mock_client)  # type: ignore[arg-type]
    service._web_search = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            [
                {
                    "title": "Sony WH-1000XM5 JB Hi-Fi",
                    "snippet": "RRP $549 AUD in Australia",
                    "url": "https://www.jbhifi.com.au/sony-xm5",
                }
            ],
            [
                {
                    "title": "Sony WH-1000XM5 eBay AU Sold",
                    "snippet": "Used selling between $280 and $340 AUD",
                    "url": "https://www.ebay.com.au/sony-xm5",
                },
                {
                    "title": "Duplicate URL check",
                    "snippet": "Same source",
                    "url": "https://www.jbhifi.com.au/sony-xm5",
                },
            ],
        ]
    )

    listing = ScrapedListing(
        url="https://www.facebook.com/marketplace/item/999",
        title="Sony WH-1000XM5 Headphones",
        asking_price=220,
        price_text="$220",
        condition="Used - Like New",
        location="Sydney, NSW",
        description="Barely used, includes case and cable.",
        seller_name="Alex",
    )

    result = await service.evaluate_marketplace_deal(listing)

    assert isinstance(result, DealAnalysis)
    assert result.url == listing.url
    assert result.item_name == "Sony WH-1000XM5 Wireless Headphones"
    assert result.asking_price == 220
    assert result.currency == "AUD"
    assert result.verdict == "Great Deal"
    assert result.original_retail_price == "$549 AUD"
    assert result.used_market_range == "$280-$340 AUD"
    assert result.suggested_offer == 210
    assert result.cool_features == [
        "Industry-leading active noise cancellation",
        "30-hour battery life with multipoint Bluetooth",
    ]
    assert result.cheaper_sources == []
    assert result.used_web_search is True
    assert result.sources == [
        "https://www.jbhifi.com.au/sony-xm5",
        "https://www.ebay.com.au/sony-xm5",
    ]
    # Verify real snippet URLs were passed into the LLM prompt
    sent_user_prompt = mock_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
    assert "URL: https://www.jbhifi.com.au/sony-xm5" in sent_user_prompt
    assert "URL: https://www.ebay.com.au/sony-xm5" in sent_user_prompt
    assert service._web_search.await_count == 2
    first_query = service._web_search.call_args_list[0].args[0]
    second_query = service._web_search.call_args_list[1].args[0]
    assert "retail" in first_query.lower() or "rrp" in first_query.lower()
    assert "used" in second_query.lower() or "secondhand" in second_query.lower()


@pytest.mark.asyncio
async def test_evaluate_marketplace_deal_overpriced_with_lower_offer(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    mock_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    return_value=_mock_openai_response(
                        {
                            "item_name": "Dyson V11 Cordless Vacuum",
                            "verdict": "Overpriced",
                            "original_retail_price": "$799 AUD",
                            "used_market_range": "$320-$400 AUD",
                            "suggested_offer": 350,
                            "reasoning": [
                                "Asking $580 is ~$180-$260 above typical AU used prices.",
                                "Close to discounted new retail pricing.",
                                "Try negotiating down to $350.",
                                "Extra 4th bullet should be trimmed.",
                            ],
                            "cool_features": [],
                            "cheaper_sources": [
                                {
                                    "title": "Gumtree AU V11",
                                    "url": "https://gumtree.com.au/v11",
                                    "price": "$350 AUD",
                                },
                                {
                                    "title": "Hallucinated Store",
                                    "url": "https://totally-made-up-store.com.au/v11",
                                    "price": "$299 AUD",
                                },
                                {
                                    "title": "Duplicate Gumtree",
                                    "url": "https://gumtree.com.au/v11",
                                    "price": "$350 AUD",
                                },
                                {
                                    "title": "Bad Scheme",
                                    "url": "javascript:alert(1)",
                                    "price": "$1",
                                },
                            ],
                        }
                    )
                )
            )
        )
    )
    service = VisionPricingService(settings, client=mock_client)  # type: ignore[arg-type]
    service._web_search = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            [{"title": "Dyson AU", "snippet": "$799 AUD retail", "url": "https://dyson.com.au/v11"}],
            [{"title": "Gumtree AU", "snippet": "Used $350 AUD", "url": "https://gumtree.com.au/v11"}],
        ]
    )

    listing = ScrapedListing(
        url="https://www.facebook.com/marketplace/item/888",
        title="Dyson V11 Vacuum",
        asking_price=580,
        price_text="A$580",
        condition="Used - Good",
        location="Melbourne, VIC",
        description="Works well, normal scuffs.",
    )

    result = await service.evaluate_marketplace_deal(listing)

    assert result.verdict == "Overpriced"
    assert result.suggested_offer == 350
    assert result.suggested_offer < listing.asking_price  # type: ignore[operator]
    assert result.reasoning.startswith("- ")
    assert len(result.reasoning.splitlines()) == 3
    assert "Extra 4th bullet" not in result.reasoning
    assert result.cool_features == []
    # Only the verified real URL survives; hallucinated, duplicate, and bad-scheme URLs are dropped
    assert result.cheaper_sources == [
        {
            "title": "Gumtree AU V11",
            "url": "https://gumtree.com.au/v11",
            "price": "$350 AUD",
        }
    ]


@pytest.mark.asyncio
async def test_evaluate_marketplace_deal_empty_search_and_malformed_llm_fallback(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)

    # Case 1: Empty web search, valid LLM response
    mock_client_ok = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    return_value=_mock_openai_response(
                        {
                            "item_name": "Custom Timber Coffee Table",
                            "verdict": "Uncertain",
                            "original_retail_price": "Unknown",
                            "used_market_range": "$120-$200 AUD",
                            "suggested_offer": 140,
                            "suggested_offer_note": "Reasonable opening offer given limited comps.",
                            "bargain_message": "Hi! Would you consider $140 for pickup this weekend?",
                            "reasoning": "- Custom furniture lacks exact RRP comps.",
                        }
                    )
                )
            )
        )
    )
    service_ok = VisionPricingService(settings, client=mock_client_ok)  # type: ignore[arg-type]
    service_ok._web_search = AsyncMock(return_value=[])  # type: ignore[method-assign]

    listing = ScrapedListing(
        url="https://www.facebook.com/marketplace/item/777",
        title="Custom Timber Coffee Table",
        asking_price=180,
        price_text="$180",
    )

    result = await service_ok.evaluate_marketplace_deal(listing)
    assert result.used_web_search is False
    assert result.sources == []
    assert result.verdict == "Uncertain"
    assert result.suggested_offer == 140

    # Case 2: Malformed LLM response does not raise
    mock_client_bad = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    return_value=SimpleNamespace(
                        choices=[SimpleNamespace(message=SimpleNamespace(content="not valid json at all"))]
                    )
                )
            )
        )
    )
    service_bad = VisionPricingService(settings, client=mock_client_bad)  # type: ignore[arg-type]
    service_bad._web_search = AsyncMock(return_value=[])  # type: ignore[method-assign]

    fallback = await service_bad.evaluate_marketplace_deal(listing)
    assert fallback.url == listing.url
    assert fallback.item_name == "Custom Timber Coffee Table"
    assert fallback.verdict == "Uncertain"
    assert fallback.suggested_offer is None
    assert fallback.used_web_search is False
    assert fallback.reasoning != ""


@pytest.mark.asyncio
async def test_duckduckgo_search_retries_once_on_transient_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    settings = _make_settings(tmp_path)
    service = VisionPricingService(settings)

    calls = 0

    class _FakeDDGS:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def text(self, query: str, max_results: int = 5):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("No results found.")
            return [
                {
                    "title": "Sony WH-1000XM5 AU",
                    "body": "RRP $549 AUD at JB Hi-Fi",
                    "href": "https://www.jbhifi.com.au/sony-xm5",
                }
            ]

    fake_mod = SimpleNamespace(DDGS=_FakeDDGS)
    monkeypatch.setitem(sys.modules, "ddgs", fake_mod)

    results = await service._search_duckduckgo("Sony WH-1000XM5 Australia price", max_results=3)
    assert calls == 2
    assert len(results) == 1
    assert results[0]["title"] == "Sony WH-1000XM5 AU"
    assert results[0]["url"] == "https://www.jbhifi.com.au/sony-xm5"


@pytest.mark.asyncio
async def test_chat_json_passes_think_false_and_falls_back_if_rejected(
    tmp_path: Path,
) -> None:
    import httpx
    from openai import BadRequestError

    settings = _make_settings(tmp_path)

    # Case 1: passes extra_body={"think": False}
    create_ok = AsyncMock(return_value=_mock_openai_response({"ok": True}))
    mock_client_ok = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_ok))
    )
    svc_ok = VisionPricingService(settings, client=mock_client_ok)  # type: ignore[arg-type]
    parsed = await svc_ok._chat_json([{"role": "user", "content": "hi"}])
    assert parsed == {"ok": True}
    assert create_ok.await_args.kwargs["extra_body"] == {"think": False}

    # Case 2: server rejects extra_body with BadRequestError -> retries without extra_body
    req = httpx.Request("POST", "http://127.0.0.1:11435/v1/chat/completions")
    resp = httpx.Response(400, request=req, json={"error": "unknown field think"})
    bad_req = BadRequestError("unknown field think", response=resp, body={"error": "unknown field think"})

    create_fallback = AsyncMock(
        side_effect=[bad_req, _mock_openai_response({"fallback": 42})]
    )
    mock_client_fb = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_fallback))
    )
    svc_fb = VisionPricingService(settings, client=mock_client_fb)  # type: ignore[arg-type]
    parsed_fb = await svc_fb._chat_json([{"role": "user", "content": "hi"}])
    assert parsed_fb == {"fallback": 42}
    assert create_fallback.await_count == 2
    assert create_fallback.await_args_list[0].kwargs["extra_body"] == {"think": False}
    assert "extra_body" not in create_fallback.await_args_list[1].kwargs


# ---------------------------------------------------------------------------
# Seller style, footer enforcement & electronics spec lookup tests
# ---------------------------------------------------------------------------


def test_ensure_listing_footer_adds_missing_and_avoids_duplication() -> None:
    loc = "123 Example St, Carlton VIC 3053"

    # Missing both Cash/PayID and Pick up
    raw = "Selling my heater, works well and clearing some space in the house."
    res = _ensure_listing_footer(raw, loc)
    assert "Cash or PayID both work." in res
    assert res.splitlines()[-1] == f"Pick up: {loc}"

    # Idempotent: calling again does not duplicate anything
    res2 = _ensure_listing_footer(res, loc)
    assert res2 == res
    assert res2.lower().count("payid") == 1
    assert res2.lower().count("pick up:") == 1

    # Already has natural Cash/PayID wording and Pick up line -> unchanged
    already_good = (
        "Switched to an Apple Watch so putting this one on sale.\n\n"
        "Cash or PayID both work.\n"
        f"Pick up: {loc}"
    )
    assert _ensure_listing_footer(already_good, loc) == already_good

    # Has inline Cash/PayID but missing Pick up -> appends Pick up only
    inline_pay = "Only used 2-3 times, works great. Happy with cash or PayID."
    res_inline = _ensure_listing_footer(inline_pay, loc)
    assert res_inline.lower().count("payid") == 1
    assert res_inline.splitlines()[-1] == f"Pick up: {loc}"

    # Has old Pick up line and missing PayID -> adds Cash/PayID before updated Pick up
    old_pickup = "Selling my desk lamp, works well.\n\nPick up: Sydney, NSW"
    res_old = _ensure_listing_footer(old_pickup, loc)
    assert "Sydney, NSW" not in res_old
    assert "Cash or PayID both work." in res_old
    assert res_old.splitlines()[-1] == f"Pick up: {loc}"

    # Wrong order (Pick up before Cash/PayID) -> Pick up moved to final line
    wrong_order = f"Selling my projector.\n\nPick up: {loc}\nCash or PayID both work."
    res_reordered = _ensure_listing_footer(wrong_order, loc)
    assert res_reordered.splitlines()[-1] == f"Pick up: {loc}"
    assert res_reordered.lower().count("pick up:") == 1
    assert res_reordered.lower().count("payid") == 1


def test_ensure_listing_footer_and_sync_deduplicate_inline_pickup() -> None:
    loc = "123 Example St, Carlton VIC 3053"

    # Exact regression case from live LLM output where "Pick up: ..." was inline on the same line
    inline_llm_output = (
        "Selling my B&B tote bag, only used a few times for work. "
        "In good condition with minor wear as shown in the photos. "
        "Cash or PayID both work. Pick up: 123 Example St, Carlton VIC 3053"
    )
    res = _ensure_listing_footer(inline_llm_output, loc)
    assert res == (
        "Selling my B&B tote bag, only used a few times for work. "
        "In good condition with minor wear as shown in the photos. "
        "Cash or PayID both work.\n"
        f"Pick up: {loc}"
    )
    assert res.lower().count("pick up:") == 1
    assert res.lower().count("carlton") == 1

    # Inline "Pickup: ..." and "Pickup <address>" variants also deduplicated
    for variant in (
        "Works great. Cash or PayID both work. Pickup: Carlton VIC 3053",
        "Works great. Cash or PayID both work. Pick-up: Sydney, NSW",
        "Works great. Cash or PayID both work. Pickup 123 Example St, Carlton VIC 3053",
        "Works great. Cash or PayID both work.\n- Pickup Sydney",
    ):
        cleaned = _ensure_listing_footer(variant, loc)
        assert cleaned.splitlines()[-1] == f"Pick up: {loc}"
        assert cleaned.lower().count("pick up") + cleaned.lower().count("pickup") + cleaned.lower().count("pick-up") == 1

    # sync_pickup_location also replaces inline "Pick up: ..." cleanly
    synced = sync_pickup_location(inline_llm_output, "Melbourne CBD, VIC")
    assert synced.splitlines()[-1] == "Pick up: Melbourne CBD, VIC"
    assert "123 Example St, Carlton VIC 3053" not in synced
    assert synced.lower().count("pick up:") == 1

    # Prose containing "on pickup" is preserved (not falsely stripped)
    prose = "Great ANC headphones.\nCash on pickup in Parramatta, PayID also fine."
    preserved = _ensure_listing_footer(prose, "Parramatta, NSW")
    assert "Cash on pickup in Parramatta" in preserved
    assert preserved.splitlines()[-1] == "Pick up: Parramatta, NSW"


def test_sync_pickup_location_updates_or_appends() -> None:
    desc = (
        "Selling my Sony WH-CH520 Headphones, barely used.\n\n"
        "Cash or PayID both work.\n"
        "Pick up: 123 Example St, Carlton VIC 3053"
    )
    updated = sync_pickup_location(desc, "Melbourne CBD, VIC")
    assert updated.splitlines()[-1] == "Pick up: Melbourne CBD, VIC"
    assert "123 Example St, Carlton VIC 3053" not in updated
    assert "Cash or PayID both work." in updated
    assert updated.lower().count("pick up:") == 1

    # Appends cleanly when no Pick up line existed
    no_pickup = "Selling my chair, works well."
    appended = sync_pickup_location(no_pickup, "Carlton VIC")
    assert appended == "Selling my chair, works well.\n\nPick up: Carlton VIC"


def test_system_prompts_embed_seller_style_examples() -> None:
    for prompt in (_SYSTEM_PROMPT_VISION, _SYSTEM_PROMPT_REFINE_DRAFT):
        assert "Xiaomi Smart Band 10" in prompt
        assert "ThinkPad X270" in prompt
        assert "Balenciaga Black Leather Stiletto Ankle Boots" in prompt
        assert "Cash or PayID" in prompt
        assert "Pick up:" in prompt


@pytest.mark.asyncio
async def test_generate_draft_electronics_confident_triggers_spec_search_only(
    tmp_path: Path,
) -> None:
    photo = _create_test_image(tmp_path / "band.png", size=(800, 600))
    loc = "123 Example St, Carlton VIC 3053"
    settings = _make_settings(tmp_path, price_markup_pct=10.0, default_location=loc)

    first_resp = _mock_openai_response(
        {
            "title": "Xiaomi Smart Band 10",
            "estimated_market_price_aud": 70,
            "price_confident": True,
            "search_query": None,
            "is_electronics": True,
            "spec_search_query": "Xiaomi Smart Band 10 key specs features",
            "category": "Electronics",
            "condition": "Used - Good",
            "description": "Switched to an Apple Watch so putting this one on sale.",
            "pricing_notes": "Typical AU secondhand price is around $70 AUD.",
        }
    )
    second_resp = _mock_openai_response(
        {
            "description": (
                "Switched to an Apple Watch so putting this one on sale. "
                "In good working condition with minor wear as shown in the photos. "
                "Battery holds for ~20 days, sleep tracking, heart rate monitor, works well with iPhone/Android."
            ),
            "estimated_market_price_aud": None,
            "pricing_notes": "",
        }
    )

    mock_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(side_effect=[first_resp, second_resp])
            )
        )
    )
    service = VisionPricingService(settings, client=mock_client)  # type: ignore[arg-type]
    service._web_search = AsyncMock(  # type: ignore[method-assign]
        return_value=[
            {
                "title": "Xiaomi Smart Band 10 Specs",
                "snippet": "Up to 21-day battery life, AMOLED display, heart rate and sleep tracking, Android & iOS.",
                "url": "https://example.com/xiaomi-band-10",
            }
        ]
    )

    draft = await service.generate_draft([photo], user_notes="Switched to Apple Watch")

    assert draft.used_web_search is True
    assert draft.estimated_market_price == 70
    assert draft.price == 75  # 70 * 1.10 = 77 -> nearest $5 is 75
    assert "sleep tracking" in draft.description
    assert "Cash or PayID both work." in draft.description
    assert draft.description.splitlines()[-1] == f"Pick up: {loc}"
    service._web_search.assert_awaited_once_with("Xiaomi Smart Band 10 key specs features")
    assert mock_client.chat.completions.create.await_count == 2


@pytest.mark.asyncio
async def test_generate_draft_electronics_uncertain_price_combines_into_one_followup(
    tmp_path: Path,
) -> None:
    photo = _create_test_image(tmp_path / "laptop.png", size=(800, 600))
    loc = "123 Example St, Carlton VIC 3053"
    settings = _make_settings(tmp_path, price_markup_pct=10.0, default_location=loc)

    first_resp = _mock_openai_response(
        {
            "title": "ThinkPad X270",
            "estimated_market_price_aud": None,
            "price_confident": False,
            "search_query": "ThinkPad X270 used price Australia AUD",
            "is_electronics": True,
            "spec_search_query": None,  # tests fallback query
            "category": "Electronics",
            "condition": "Used - Good",
            "description": "Selling my ThinkPad X270, upgraded recently so no longer need this.",
            "pricing_notes": "Need AU used market pricing.",
        }
    )
    combined_resp = _mock_openai_response(
        {
            "estimated_market_price_aud": 250,
            "pricing_notes": "AU Gumtree/eBay sold listings sit around $250 AUD.",
            "description": (
                "Selling my ThinkPad X270, upgraded recently so no longer need this. "
                "Well maintained and in good working condition.\n\n"
                "More specs as below:\n"
                "- Intel Core i5 7th Gen\n"
                "- 8GB RAM, 256GB SSD\n"
                "- 12.5\" display, USB-C & HDMI\n\n"
                "Cash or PayID both work.\n"
                f"Pick up: {loc}"
            ),
        }
    )

    mock_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(side_effect=[first_resp, combined_resp])
            )
        )
    )
    service = VisionPricingService(settings, client=mock_client)  # type: ignore[arg-type]
    service._web_search = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            [
                {
                    "title": "ThinkPad X270 eBay AU",
                    "snippet": "Refurbished ThinkPad X270 selling around $250 AUD",
                    "url": "https://example.com/price",
                }
            ],
            [
                {
                    "title": "Lenovo ThinkPad X270 Specs",
                    "snippet": "Intel Core i5 7th Gen, 8GB RAM, 256GB SSD, 12.5-inch screen, USB-C, HDMI.",
                    "url": "https://example.com/specs",
                }
            ],
        ]
    )

    draft = await service.generate_draft([photo])

    # Both searches ran, but ONLY ONE follow-up LLM call (total 2 LLM calls)
    assert service._web_search.await_count == 2
    searched_queries = [c.args[0] for c in service._web_search.call_args_list]
    assert "ThinkPad X270 used price Australia AUD" in searched_queries
    assert "ThinkPad X270 key specs features" in searched_queries
    assert mock_client.chat.completions.create.await_count == 2

    # Follow-up prompt received both pricing and spec snippets
    followup_user_msg = mock_client.chat.completions.create.call_args_list[1].kwargs["messages"][1]["content"]
    assert "250 AUD" in followup_user_msg
    assert "Intel Core i5 7th Gen" in followup_user_msg

    assert draft.used_web_search is True
    assert draft.estimated_market_price == 250
    assert draft.price == 275  # 250 * 1.10 = 275
    assert "More specs as below:" in draft.description
    assert draft.description.lower().count("payid") == 1
    assert draft.description.lower().count("pick up:") == 1
    assert draft.description.splitlines()[-1] == f"Pick up: {loc}"


@pytest.mark.asyncio
async def test_refine_draft_preserves_style_and_footer(tmp_path: Path) -> None:
    loc = "123 Example St, Carlton VIC 3053"
    settings = _make_settings(tmp_path, default_location=loc)
    original = ListingDraft(
        title="Full HD Projector",
        price=120,
        currency="AUD",
        category="Electronics",
        condition="Used - Good",
        description=(
            "Selling my Full HD projector, barely used.\n\n"
            "Cash or PayID both work.\n"
            f"Pick up: {loc}"
        ),
        location=loc,
        photo_paths=["/tmp/p1.jpg"],
    )

    # Simulate a small local model forgetting Cash/PayID and Pick up during refinement
    mock_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    return_value=_mock_openai_response(
                        {
                            "title": "Full HD Projector",
                            "price": 100,
                            "category": "Electronics",
                            "condition": "Used - Good",
                            "description": "Selling my Full HD projector, barely used, includes remote and HDMI cable.",
                            "location": "Carlton VIC 3053",
                            "pricing_notes": "Lowered to $100.",
                        }
                    )
                )
            )
        )
    )

    service = VisionPricingService(settings, client=mock_client)  # type: ignore[arg-type]
    refined = await service.refine_draft(original, "Drop price to $100 and mention remote & HDMI cable")

    assert refined.price == 100
    assert "remote and HDMI cable" in refined.description
    assert "Cash or PayID both work." in refined.description
    assert refined.description.splitlines()[-1] == "Pick up: Carlton VIC 3053"
    assert refined.description.lower().count("pick up:") == 1


def test_sync_fb_listings_insert_dedupe_and_update(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    db.init_db()

    # Seed one existing listing created via the bot (without listing_url yet)
    existing_draft = ListingDraft(
        title="Sony WH-1000XM5 Headphones",
        price=350,
        currency="AUD",
        category="Electronics",
        condition="Used - Like New",
        description="- Great condition",
        location="Sydney, NSW",
        photo_paths=[],
    )
    existing_id = db.create_listing(existing_draft, listing_url=None)

    items = [
        # Matches existing by case-insensitive title -> updates price & listing_url
        {
            "title": "sony wh-1000xm5 headphones",
            "price": 320,
            "listing_url": "https://www.facebook.com/marketplace/item/111222333/",
            "currency": "AUD",
            "location": "Sydney, NSW",
        },
        # New listing -> inserted as active
        {
            "title": "MacBook Pro 14",
            "price": 1250,
            "listing_url": "https://www.facebook.com/marketplace/item/444555666/",
            "currency": "AUD",
            "location": "Melbourne, VIC",
        },
        # Blank title -> skipped
        {
            "title": "   ",
            "price": 50,
            "listing_url": "https://www.facebook.com/marketplace/item/999/",
        },
    ]

    added, updated = db.sync_fb_listings(items)
    assert (added, updated) == (1, 1)

    active = db.list_active_listings()
    assert len(active) == 2

    rec_existing = db.get_listing(existing_id)
    assert rec_existing is not None
    assert rec_existing.price == 320
    assert rec_existing.listing_url == "https://www.facebook.com/marketplace/item/111222333/"

    # Re-syncing identical items is idempotent
    added2, updated2 = db.sync_fb_listings(items)
    assert (added2, updated2) == (0, 0)
    assert len(db.list_active_listings()) == 2

    # Matching by exact listing_url updates price even if title changed slightly
    added3, updated3 = db.sync_fb_listings(
        [
            {
                "title": "MacBook Pro 14 M3",
                "price": 1190,
                "listing_url": "https://www.facebook.com/marketplace/item/444555666/",
                "currency": "AUD",
                "location": "Melbourne, VIC",
            }
        ]
    )
    assert (added3, updated3) == (0, 1)
    macbook = [r for r in db.list_active_listings() if r.listing_url == "https://www.facebook.com/marketplace/item/444555666/"][0]
    assert macbook.price == 1190


def test_sync_fb_listings_sets_and_backfills_created_at_for_days_unsold(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    db.init_db()

    ten_days_ago = (datetime.now(timezone.utc) - timedelta(days=10)).replace(microsecond=0).isoformat()
    twenty_five_days_ago = (datetime.now(timezone.utc) - timedelta(days=25)).replace(microsecond=0).isoformat()

    # 1. Existing listing originally synced with today's timestamp (no listed_at)
    added, updated = db.sync_fb_listings(
        [
            {
                "title": "Bike",
                "price": 100,
                "listing_url": "",
                "currency": "AUD",
                "location": "Melbourne, VIC",
            }
        ]
    )
    assert (added, updated) == (1, 0)
    summary_before = {row["title"]: row for row in db.get_unsold_summary()}
    assert summary_before["Bike"]["days_unsold"] == 0

    # 2. Sync again with real listed_at: backfills existing row AND sets created_at on new insert
    added2, updated2 = db.sync_fb_listings(
        [
            {
                "title": "Bike",
                "price": 100,
                "listing_url": "",
                "currency": "AUD",
                "location": "Melbourne, VIC",
                "listed_at": twenty_five_days_ago,
            },
            {
                "title": "Sony Headphone",
                "price": 30,
                "listing_url": "",
                "currency": "AUD",
                "location": "Melbourne, VIC",
                "listed_at": ten_days_ago,
            },
        ]
    )
    assert (added2, updated2) == (1, 1)

    summary_after = {row["title"]: row for row in db.get_unsold_summary()}
    assert summary_after["Bike"]["created_at"] == twenty_five_days_ago
    assert summary_after["Bike"]["days_unsold"] == 25
    assert summary_after["Sony Headphone"]["created_at"] == ten_days_ago
    assert summary_after["Sony Headphone"]["days_unsold"] == 10

    # 3. Re-syncing identical listed_at is idempotent
    added3, updated3 = db.sync_fb_listings(
        [
            {
                "title": "Bike",
                "price": 100,
                "listing_url": "",
                "currency": "AUD",
                "location": "Melbourne, VIC",
                "listed_at": twenty_five_days_ago,
            },
            {
                "title": "Sony Headphone",
                "price": 30,
                "listing_url": "",
                "currency": "AUD",
                "location": "Melbourne, VIC",
                "listed_at": ten_days_ago,
            },
        ]
    )
    assert (added3, updated3) == (0, 0)


def test_sync_fb_listings_replaces_null_and_ad_center_urls_and_preserves_valid_url(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    db.init_db()

    def _draft(title: str, price: int) -> ListingDraft:
        return ListingDraft(
            title=title,
            price=price,
            currency="AUD",
            category="Other",
            condition="Used - Good",
            description="Test",
            location="Melbourne, VIC",
            photo_paths=[],
        )

    id_null = db.create_listing(_draft("Bike", 100), listing_url=None)
    id_ad = db.create_listing(
        _draft("Brown Leather Tote Bag", 120),
        listing_url="https://www.facebook.com/ad_center/create/listingad/?entry_point=COMPOSER_REDIRECT&target_id=99999999999999999",
    )
    id_valid = db.create_listing(
        _draft("Heater", 40),
        listing_url="https://www.facebook.com/marketplace/item/1694134612069191/",
    )

    added, updated = db.sync_fb_listings(
        [
            {
                "title": "Bike",
                "price": 100,
                "listing_url": "https://www.facebook.com/marketplace/item/2367856914067392/",
                "currency": "AUD",
                "location": "Melbourne, VIC",
            },
            {
                "title": "Brown Leather Tote Bag",
                "price": 120,
                "listing_url": "https://www.facebook.com/marketplace/item/1223357283512559/",
                "currency": "AUD",
                "location": "Melbourne, VIC",
            },
            # Non-item / empty URL must NOT overwrite an existing valid /marketplace/item/ URL
            {
                "title": "Heater",
                "price": 40,
                "listing_url": "https://www.facebook.com/ad_center/create/listingad/?entry_point=COMPOSER_REDIRECT",
                "currency": "AUD",
                "location": "Melbourne, VIC",
            },
        ]
    )

    assert (added, updated) == (0, 2)
    assert db.get_listing(id_null).listing_url == "https://www.facebook.com/marketplace/item/2367856914067392/"  # type: ignore[union-attr]
    assert db.get_listing(id_ad).listing_url == "https://www.facebook.com/marketplace/item/1223357283512559/"  # type: ignore[union-attr]
    assert db.get_listing(id_valid).listing_url == "https://www.facebook.com/marketplace/item/1694134612069191/"  # type: ignore[union-attr]
