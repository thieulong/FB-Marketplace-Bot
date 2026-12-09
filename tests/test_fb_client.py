"""Unit tests for FBMarketplaceClient and shell launcher/uninstaller scripts."""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fb_bot.config import Settings
from fb_bot.fb_client import (
    FBMarketplaceClient,
    FacebookAuthError,
    _extract_listing_urls_from_text,
    _extract_published_listing_url,
    _extract_suburb_fallback,
    _parse_listed_at,
    _parse_price_aud,
    _resolve_category_candidates,
    is_marketplace_item_url,
)
from fb_bot.models import ListingDraft, ScrapedListing


class FakeLocator:
    """Minimal async Playwright Locator double."""

    def __init__(
        self,
        name: str,
        page: FakePage,
        visible: bool = True,
        count_val: int = 1,
        fail_on_click: Exception | None = None,
    ) -> None:
        self.name = name
        self.page = page
        self._visible = visible
        self._count = count_val
        self._fail_on_click = fail_on_click

    @property
    def first(self) -> FakeLocator:
        return self

    async def is_visible(self, timeout: int = 3000) -> bool:
        return self._visible

    async def count(self) -> int:
        return self._count

    async def click(self) -> None:
        if self._fail_on_click is not None:
            raise self._fail_on_click
        self.page.events.append(("click", self.name))
        if self.name == "button:Publish":
            self.page.url = self.page.post_publish_url

    async def fill(self, value: str) -> None:
        self.page.events.append(("fill", self.name, value))

    async def set_input_files(self, files: list[str]) -> None:
        self.page.events.append(("upload", files))


class FakeKeyboard:
    def __init__(self, page: FakePage) -> None:
        self.page = page

    async def type(self, text: str) -> None:
        self.page.events.append(("type", text))

    async def press(self, key: str) -> None:
        self.page.events.append(("press", key))


class FakeThreadRow:
    def __init__(self, href: str, text: str) -> None:
        self._href = href
        self._text = text

    async def get_attribute(self, name: str) -> str | None:
        return self._href if name == "href" else None

    async def inner_text(self) -> str:
        return self._text


class FakeThreadListLocator:
    def __init__(self, rows: list[FakeThreadRow]) -> None:
        self._rows = rows

    async def count(self) -> int:
        return len(self._rows)

    def nth(self, idx: int) -> FakeThreadRow:
        return self._rows[idx]


class FakeElement:
    def __init__(self, text: str = "", attrs: dict[str, str] | None = None) -> None:
        self._text = text
        self._attrs = attrs or {}

    @property
    def first(self) -> FakeElement:
        return self

    async def count(self) -> int:
        return 1

    async def inner_text(self) -> str:
        return self._text

    async def get_attribute(self, name: str) -> str | None:
        return self._attrs.get(name)


class FakeElementListLocator:
    def __init__(self, elements: list[FakeElement]) -> None:
        self._elements = elements

    @property
    def first(self) -> Any:
        if self._elements:
            return self._elements[0]
        return FakeElementListLocator([])

    async def count(self) -> int:
        return len(self._elements)

    def nth(self, idx: int) -> FakeElement:
        return self._elements[idx]

    async def inner_text(self) -> str:
        return self._elements[0]._text if self._elements else ""

    async def get_attribute(self, name: str) -> str | None:
        return self._elements[0]._attrs.get(name) if self._elements else None


class FakePage:
    """Minimal async Playwright Page double."""

    def __init__(
        self,
        goto_url: str = "https://www.facebook.com/marketplace/create/item",
        post_publish_url: str = "https://www.facebook.com/marketplace/item/987654321/",
        login_form_visible: bool = False,
        login_modal_visible: bool = False,
        fail_publish: Exception | None = None,
        fail_composer: Exception | None = None,
        goto_delay: float = 0.0,
        inbox_rows_by_url: dict[str, list[FakeThreadRow]] | None = None,
        composer_visible: bool = True,
        selector_elements: dict[str, list[FakeElement]] | None = None,
        page_title: str = "",
        goto_error_on_substr: str | None = None,
        modal_on_url_substr: str | None = None,
    ) -> None:
        self.url = ""
        self.goto_url = goto_url
        self.post_publish_url = post_publish_url
        self.login_form_visible = login_form_visible
        self.login_modal_visible = login_modal_visible
        self.fail_publish = fail_publish
        self.fail_composer = fail_composer
        self.goto_delay = goto_delay
        self.inbox_rows_by_url = inbox_rows_by_url or {}
        self.composer_visible = composer_visible
        self.selector_elements = selector_elements or {}
        self.page_title = page_title
        self.goto_error_on_substr = goto_error_on_substr
        self.modal_on_url_substr = modal_on_url_substr
        self.events: list[tuple[Any, ...]] = []
        self.keyboard = FakeKeyboard(self)

    async def title(self) -> str:
        return self.page_title

    async def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 30000) -> None:
        self.events.append(("goto_start", url))
        if self.goto_error_on_substr and self.goto_error_on_substr in url:
            raise RuntimeError(f"Navigation failed for {url}")
        if self.goto_delay > 0:
            await asyncio.sleep(self.goto_delay)
        self.url = self.goto_url if self.goto_url != "__echo__" else url
        self.events.append(("goto_end", self.url))

    async def screenshot(self, path: str, full_page: bool = True) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"FAKEPNG")
        self.events.append(("screenshot", path, full_page))

    async def wait_for_url(self, pattern: Any, timeout: int = 15000) -> None:
        if isinstance(pattern, re.Pattern) and pattern.search(self.url):
            return
        raise TimeoutError("URL did not match pattern")

    def locator(self, selector: str) -> Any:
        if selector in self.selector_elements:
            return FakeElementListLocator(self.selector_elements[selector])
        if selector in ('input[name="email"]', 'input[name="pass"]', 'form[action*="login"] input[type="password"]'):
            return FakeLocator(selector, self, visible=self.login_form_visible)
        if selector.startswith('[role="dialog"]'):
            modal_vis = self.login_modal_visible or (
                bool(self.modal_on_url_substr) and self.modal_on_url_substr in self.url
            )
            return FakeLocator(selector, self, visible=modal_vis)
        if selector.startswith('input[type="file"]'):
            return FakeLocator(selector, self, visible=True, count_val=1)
        if "messages/t/" in selector or "marketplace/inbox/" in selector or '[role="row"]' in selector:
            rows = self.inbox_rows_by_url.get(self.url, [])
            return FakeThreadListLocator(rows)
        if "contenteditable" in selector or "Message" in selector:
            return FakeLocator(selector, self, visible=self.composer_visible, fail_on_click=self.fail_composer)
        return FakeLocator(selector, self, visible=False, count_val=0)

    def get_by_label(self, label: Any) -> FakeLocator:
        label_str = label.pattern if isinstance(label, re.Pattern) else str(label)
        return FakeLocator(f"label:{label_str}", self, visible=True)

    def get_by_role(self, role: str, name: Any = None) -> FakeLocator:
        name_str = ""
        if isinstance(name, re.Pattern):
            name_str = name.pattern.strip("^$")
        elif name is not None:
            name_str = str(name)
        if role == "textbox" and "message" in name_str.lower():
            return FakeLocator(
                f"{role}:{name_str}",
                self,
                visible=self.composer_visible,
                fail_on_click=self.fail_composer,
            )
        fail = self.fail_publish if (role == "button" and "publish" in name_str.lower()) else None
        return FakeLocator(f"{role}:{name_str}", self, visible=True, fail_on_click=fail)

    def get_by_text(self, text: Any) -> FakeLocator:
        text_str = text.pattern if isinstance(text, re.Pattern) else str(text)
        return FakeLocator(f"text:{text_str}", self, visible=True)


class FakeContext:
    def __init__(
        self,
        page: FakePage,
        cookies: list[dict[str, str]] | None = None,
    ) -> None:
        self.pages = [page]
        self.closed = False
        self.added_cookies_calls: list[list[dict[str, Any]]] = []
        self.storage_state_paths: list[str] = []
        self._cookies = (
            [{"name": "c_user", "value": "10001"}, {"name": "xs", "value": "xs-token"}]
            if cookies is None
            else cookies
        )

    async def new_page(self) -> FakePage:
        return self.pages[0]

    async def cookies(self, url: str = "") -> list[dict[str, str]]:
        return list(self._cookies)

    async def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
        self.added_cookies_calls.append(list(cookies))
        self._cookies.extend(cookies)

    async def storage_state(self, path: str | None = None) -> dict[str, Any]:
        state = {"cookies": list(self._cookies), "origins": []}
        if path:
            self.storage_state_paths.append(path)
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(json.dumps(state), encoding="utf-8")
        return state

    async def close(self) -> None:
        self.closed = True


class FakeChromium:
    def __init__(self, context: FakeContext) -> None:
        self.context = context
        self.launch_calls: list[dict[str, Any]] = []

    async def launch_persistent_context(self, **kwargs: Any) -> FakeContext:
        self.launch_calls.append(kwargs)
        return self.context


class FakePlaywright:
    def __init__(self, context: FakeContext) -> None:
        self.chromium = FakeChromium(context)
        self.stopped = False

    async def start(self) -> FakePlaywright:
        return self

    async def stop(self) -> None:
        self.stopped = True


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        telegram_bot_token="test-token",
        allowed_telegram_user_id=123456,
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "bot.db",
        fb_profile_dir=tmp_path / "data" / "fb_profile",
        photos_dir=tmp_path / "data" / "photos",
        screenshots_dir=tmp_path / "data" / "screenshots",
        fb_headless=True,
    )


def _make_draft(photo_count: int = 2) -> ListingDraft:
    return ListingDraft(
        title="Sony WH-1000XM5 Headphones",
        price=350,
        currency="AUD",
        category="Electronics",
        condition="Used - Like New",
        description="- Great condition\n- Includes carrying case\n- Pickup Sydney CBD",
        location="Sydney, NSW",
        photo_paths=[f"/tmp/photo_{i}.jpg" for i in range(photo_count)],
    )


@pytest.mark.asyncio
async def test_publish_listing_success_fills_form_and_caps_photos(tmp_path: Path) -> None:
    page = FakePage()
    context = FakeContext(page)
    pw = FakePlaywright(context)
    client = FBMarketplaceClient(_make_settings(tmp_path), playwright_factory=lambda: pw, action_delay=(0.0, 0.0))

    draft = _make_draft(photo_count=12)
    result = await client.publish_listing(draft)

    assert result.success is True
    assert result.listing_url == "https://www.facebook.com/marketplace/item/987654321/"
    assert result.error is None
    assert result.screenshot_path is None

    # Verify persistent context used configured profile dir, full Chromium channel, and AU locale
    assert len(pw.chromium.launch_calls) == 1
    launch_kwargs = pw.chromium.launch_calls[0]
    assert launch_kwargs["headless"] is True
    assert launch_kwargs["channel"] == "chromium"
    assert launch_kwargs["locale"] == "en-AU"
    assert launch_kwargs["timezone_id"] == "Australia/Melbourne"
    assert launch_kwargs["viewport"] == {"width": 1280, "height": 900}
    assert launch_kwargs["user_data_dir"] == str(tmp_path / "data" / "fb_profile")

    # Verify photos capped to 10
    uploads = [ev for ev in page.events if ev[0] == "upload"]
    assert len(uploads) == 1
    assert len(uploads[0][1]) == 10

    # Verify key fields filled and Next -> Publish clicked
    fills = {ev[1]: ev[2] for ev in page.events if ev[0] == "fill"}
    assert "Sony WH-1000XM5 Headphones" in fills.values()
    assert "350" in fills.values()
    assert draft.description in fills.values()
    assert "Sydney, NSW" in fills.values()

    clicks = [ev[1] for ev in page.events if ev[0] == "click"]
    assert "button:Next" in clicks
    assert "button:Publish" in clicks

    await client.close()
    assert context.closed is True
    assert pw.stopped is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "redirect_url,expected_substr",
    [
        ("https://www.facebook.com/login/?next=marketplace", "logged out"),
        ("https://www.facebook.com/checkpoint/12345/", "checkpoint"),
    ],
)
async def test_publish_detects_auth_redirect_and_captures_screenshot(
    tmp_path: Path,
    redirect_url: str,
    expected_substr: str,
) -> None:
    page = FakePage(goto_url=redirect_url)
    context = FakeContext(page)
    pw = FakePlaywright(context)
    client = FBMarketplaceClient(_make_settings(tmp_path), playwright_factory=lambda: pw, action_delay=(0.0, 0.0))

    result = await client.publish_listing(_make_draft())

    assert result.success is False
    assert result.error is not None
    assert expected_substr in result.error.lower()
    assert result.screenshot_path is not None
    assert Path(result.screenshot_path).exists()
    assert Path(result.screenshot_path).parent == tmp_path / "data" / "screenshots"


@pytest.mark.asyncio
async def test_publish_exception_captures_full_page_screenshot(tmp_path: Path) -> None:
    page = FakePage(fail_publish=RuntimeError("Publish button timed out"))
    context = FakeContext(page)
    pw = FakePlaywright(context)
    client = FBMarketplaceClient(_make_settings(tmp_path), playwright_factory=lambda: pw, action_delay=(0.0, 0.0))

    result = await client.publish_listing(_make_draft())

    assert result.success is False
    assert result.error == "Publish button timed out"
    assert result.screenshot_path is not None
    assert Path(result.screenshot_path).exists()


@pytest.mark.asyncio
async def test_check_session_true_and_false(tmp_path: Path) -> None:
    ok_page = FakePage(goto_url="https://www.facebook.com/marketplace/create/item")
    client_ok = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(ok_page)),
        action_delay=(0.0, 0.0),
    )
    assert await client_ok.check_session() is True

    bad_page = FakePage(goto_url="https://www.facebook.com/login/")
    client_bad = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(bad_page)),
        action_delay=(0.0, 0.0),
    )
    assert await client_bad.check_session() is False


@pytest.mark.asyncio
async def test_lock_serializes_concurrent_operations(tmp_path: Path) -> None:
    page = FakePage(goto_delay=0.05)
    context = FakeContext(page)
    pw = FakePlaywright(context)
    client = FBMarketplaceClient(_make_settings(tmp_path), playwright_factory=lambda: pw, action_delay=(0.0, 0.0))

    await asyncio.gather(
        client.check_session(),
        client.check_session(),
    )

    goto_events = [ev[0] for ev in page.events if ev[0] in ("goto_start", "goto_end")]
    # Because self._lock serializes both calls, they must never interleave
    assert goto_events == ["goto_start", "goto_end", "goto_start", "goto_end"]


@pytest.mark.asyncio
async def test_poll_marketplace_messages_extracts_inbound_and_skips_outbound(tmp_path: Path) -> None:
    rows = [
        FakeThreadRow(
            "/messages/t/111222333/",
            "Alice Smith · Sony WH-1000XM5 Headphones\nIs this still available?\n2m",
        ),
        FakeThreadRow(
            "/messages/t/444555666/",
            "Bob Jones · IKEA Desk\nYou: Yes it is still available!\n5m",
        ),
        FakeThreadRow(
            "/marketplace/inbox/777888999/",
            "Carol Lee\nCoffee Grinder\nWould you take $80 cash today?\nYesterday",
        ),
    ]
    page = FakePage(
        goto_url="__echo__",
        inbox_rows_by_url={"https://www.facebook.com/marketplace/inbox/": rows},
    )
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )

    messages = await client.poll_marketplace_messages()
    assert len(messages) == 2

    assert messages[0].thread_id == "111222333"
    assert messages[0].buyer_name == "Alice Smith"
    assert messages[0].listing_title == "Sony WH-1000XM5 Headphones"
    assert messages[0].message_text == "Is this still available?"
    assert messages[0].message_id is not None

    assert messages[1].thread_id == "777888999"
    assert messages[1].buyer_name == "Carol Lee"
    assert messages[1].listing_title == "Coffee Grinder"
    assert messages[1].message_text == "Would you take $80 cash today?"

    # Polling again produces identical stable message_id for deduplication
    messages_second = await client.poll_marketplace_messages()
    assert messages_second[0].message_id == messages[0].message_id


@pytest.mark.asyncio
async def test_poll_marketplace_messages_fallback_and_auth_redirect(tmp_path: Path) -> None:
    # Fallback to /messages/t/ when /marketplace/inbox/ has no threads
    fallback_rows = [
        FakeThreadRow("/messages/t/999000/", "Dave · Bike\nCan I pick up tonight?"),
    ]
    page = FakePage(
        goto_url="__echo__",
        inbox_rows_by_url={"https://www.facebook.com/messages/t/": fallback_rows},
    )
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )
    msgs = await client.poll_marketplace_messages()
    assert len(msgs) == 1
    assert msgs[0].thread_id == "999000"

    # Auth redirect raises FacebookAuthError instead of silently returning []
    auth_page = FakePage(goto_url="https://www.facebook.com/checkpoint/999/")
    auth_client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(auth_page)),
        action_delay=(0.0, 0.0),
    )
    with pytest.raises(FacebookAuthError, match="checkpoint"):
        await auth_client.poll_marketplace_messages()

    # Missing c_user cookie raises FacebookAuthError immediately
    no_cookie_client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(FakePage(goto_url="__echo__"), cookies=[])),
        action_delay=(0.0, 0.0),
    )
    with pytest.raises(FacebookAuthError, match=r"\./start\.sh --login"):
        await no_cookie_client.poll_marketplace_messages()

    # "See more on Facebook" login modal raises FacebookAuthError
    modal_page = FakePage(goto_url="__echo__", login_modal_visible=True)
    modal_client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(modal_page)),
        action_delay=(0.0, 0.0),
    )
    with pytest.raises(FacebookAuthError, match="login modal"):
        await modal_client.poll_marketplace_messages()


@pytest.mark.asyncio
async def test_send_messenger_reply_success_and_error_screenshot(tmp_path: Path) -> None:
    page = FakePage(goto_url="__echo__")
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )

    res = await client.send_messenger_reply("111222333", "Yes, still available for pickup in Sydney!")
    assert res.success is True
    assert res.listing_url == "https://www.facebook.com/messages/t/111222333"
    assert ("fill", "textbox:message", "Yes, still available for pickup in Sydney!") in page.events
    assert ("press", "Enter") in page.events

    # Error path captures screenshot
    fail_page = FakePage(goto_url="__echo__", composer_visible=False)
    fail_client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(fail_page)),
        action_delay=(0.0, 0.0),
    )
    fail_res = await fail_client.send_messenger_reply("111222333", "Hello")
    assert fail_res.success is False
    assert fail_res.error is not None
    assert fail_res.screenshot_path is not None
    assert Path(fail_res.screenshot_path).exists()


@pytest.mark.asyncio
async def test_lock_serializes_publish_and_messenger_operations(tmp_path: Path) -> None:
    page = FakePage(goto_delay=0.05)
    context = FakeContext(page)
    pw = FakePlaywright(context)
    client = FBMarketplaceClient(_make_settings(tmp_path), playwright_factory=lambda: pw, action_delay=(0.0, 0.0))

    await asyncio.gather(
        client.publish_listing(_make_draft()),
        client.poll_marketplace_messages(),
        client.send_messenger_reply("111222333", "Hi!"),
    )

    goto_events = [ev[0] for ev in page.events if ev[0] in ("goto_start", "goto_end")]
    # Every goto_start must be immediately followed by goto_end (no interleaving across lock)
    assert len(goto_events) >= 6
    for i in range(0, len(goto_events), 2):
        assert goto_events[i : i + 2] == ["goto_start", "goto_end"]


def test_shell_scripts_syntax_and_executable() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    for script_name in ("start.sh", "uninstall.sh"):
        script = repo_root / script_name
        assert script.exists(), f"Missing {script_name}"
        assert os.access(script, os.X_OK), f"{script_name} is not executable"
        proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert proc.returncode == 0, f"bash -n failed for {script_name}: {proc.stderr}"


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.facebook.com/marketplace/item/1234567890/", True),
        ("https://facebook.com/marketplace/item/1234567890", True),
        ("https://m.facebook.com/marketplace/item/1234567890/?ref=search", True),
        ("https://fb.com/marketplace/item/987654321", True),
        ("http://www.facebook.com/marketplace/item/5551234/", True),
        ("https://www.facebook.com/share/1AbCdEfGhI/?mibextid=wwXIfr", True),
        ("https://m.facebook.com/share/1AbCdEfGhI/", True),
        ("https://fb.com/share/1AbCdEfGhI", True),
        ("https://www.facebook.com/share/p/1AbCdEfG/", True),
        ("https://www.facebook.com/share/r/1XyZ987/", True),
        ("https://fb.me/1AbCdEfGhI", True),
        ("https://www.facebook.com/marketplace/item/", False),
        ("https://www.facebook.com/marketplace/", False),
        ("https://www.facebook.com/share/", False),
        ("https://fb.me/", False),
        ("https://notfacebook.com/marketplace/item/123456/", False),
        ("https://notfacebook.com/share/1AbCdEfGhI/", False),
        ("https://www.ebay.com.au/itm/123456", False),
        ("", False),
    ],
)
def test_is_marketplace_item_url(url: str, expected: bool) -> None:
    assert is_marketplace_item_url(url) is expected
    assert FBMarketplaceClient.is_marketplace_item_url(url) is expected


@pytest.mark.parametrize(
    "price_text,expected",
    [
        ("$120", 120),
        ("A$1,250", 1250),
        ("AU$85", 85),
        ("AU$1,250.00", 1250),
        ("AUD 420", 420),
        ("Free", 0),
        ("FREE", 0),
        ("$120 $150", 120),
        ("Contact seller", None),
        ("", None),
    ],
)
def test_parse_price_aud(price_text: str, expected: int | None) -> None:
    assert _parse_price_aud(price_text) == expected
    assert FBMarketplaceClient._parse_price_aud(price_text) == expected


@pytest.mark.asyncio
async def test_fetch_marketplace_listing_extracts_fields_and_caps_images(tmp_path: Path) -> None:
    listing_url = "https://www.facebook.com/marketplace/item/1234567890/"
    main_text = (
        "Sony WH-1000XM5 Headphones\n"
        "A$1,250\n"
        "Listed 2 days ago in Sydney, NSW\n"
        "Details\n"
        "Condition\n"
        "Used - Like New\n"
        "Mint condition with original case and USB-C cable.\n"
        "Pickup near Town Hall.\n"
        "Seller information\n"
        "Alex Chen\n"
        "Joined Facebook in 2016"
    )
    page = FakePage(
        goto_url="__echo__",
        selector_elements={
            '[role="main"]': [FakeElement(text=main_text)],
            '[role="main"] h1': [FakeElement(text="Sony WH-1000XM5 Headphones")],
            '[role="main"] img[src*="scontent"]': [
                FakeElement(attrs={"src": "https://scontent.fbcdn.net/v/photo1.jpg"}),
                FakeElement(attrs={"src": "https://scontent.fbcdn.net/v/emoji.php/icon.png"}),
                FakeElement(attrs={"src": "https://scontent.fbcdn.net/v/photo2.jpg"}),
                FakeElement(attrs={"src": "https://scontent.fbcdn.net/v/photo3.jpg"}),
                FakeElement(attrs={"src": "https://scontent.fbcdn.net/v/photo4.jpg"}),
            ],
        },
    )
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )

    scraped = await client.fetch_marketplace_listing(listing_url)

    assert isinstance(scraped, ScrapedListing)
    assert scraped.error is None
    assert scraped.url == listing_url
    assert scraped.title == "Sony WH-1000XM5 Headphones"
    assert scraped.price_text == "A$1,250"
    assert scraped.asking_price == 1250
    assert scraped.condition == "Used - Like New"
    assert scraped.location == "Sydney, NSW"
    assert "Mint condition" in scraped.description
    assert scraped.seller_name == "Alex Chen"
    assert scraped.image_urls == [
        "https://scontent.fbcdn.net/v/photo1.jpg",
        "https://scontent.fbcdn.net/v/photo2.jpg",
        "https://scontent.fbcdn.net/v/photo3.jpg",
    ]


@pytest.mark.asyncio
async def test_fetch_marketplace_listing_meta_fallback_and_free_item(tmp_path: Path) -> None:
    listing_url = "https://m.facebook.com/marketplace/item/99887766/"
    page = FakePage(
        goto_url="__echo__",
        selector_elements={
            'meta[property="og:title"]': [FakeElement(attrs={"content": "IKEA Billy Bookcase | Facebook"})],
            'meta[property="og:description"]': [FakeElement(attrs={"content": "Free bookcase pickup in Melbourne"})],
            'meta[property="og:image"]': [FakeElement(attrs={"content": "https://scontent.fbcdn.net/v/bookcase.jpg"})],
        },
    )
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )

    scraped = await client.fetch_marketplace_listing(listing_url)

    assert scraped.error is None
    assert scraped.title == "IKEA Billy Bookcase"
    assert scraped.asking_price == 0
    assert scraped.price_text == "Free"
    assert scraped.description == "Free bookcase pickup in Melbourne"
    assert scraped.image_urls == ["https://scontent.fbcdn.net/v/bookcase.jpg"]


@pytest.mark.asyncio
async def test_fetch_marketplace_listing_invalid_url_skips_browser(tmp_path: Path) -> None:
    pw = FakePlaywright(FakeContext(FakePage()))
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: pw,
        action_delay=(0.0, 0.0),
    )

    scraped = await client.fetch_marketplace_listing("https://example.com/item/123")

    assert scraped.error == "Not a valid Facebook Marketplace item URL."
    assert len(pw.chromium.launch_calls) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "redirect_url,expected_substr",
    [
        ("https://www.facebook.com/login/?next=marketplace", "logged out"),
        ("https://www.facebook.com/checkpoint/999/", "checkpoint"),
    ],
)
async def test_fetch_marketplace_listing_login_or_checkpoint_redirect(
    tmp_path: Path,
    redirect_url: str,
    expected_substr: str,
) -> None:
    page = FakePage(goto_url=redirect_url)
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )

    scraped = await client.fetch_marketplace_listing("https://www.facebook.com/marketplace/item/123456/")

    assert scraped.error is not None
    assert expected_substr in scraped.error.lower()


@pytest.mark.asyncio
async def test_fetch_marketplace_listing_unavailable_item(tmp_path: Path) -> None:
    page = FakePage(
        goto_url="__echo__",
        selector_elements={
            '[role="main"]': [FakeElement(text="This listing isn't available anymore.")],
        },
    )
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )

    scraped = await client.fetch_marketplace_listing("https://www.facebook.com/marketplace/item/123456/")

    assert scraped.error is not None
    assert "unavailable" in scraped.error.lower()


@pytest.mark.asyncio
async def test_lock_serializes_fetch_marketplace_listing_with_publish_and_poll(tmp_path: Path) -> None:
    page = FakePage(
        goto_delay=0.05,
        selector_elements={
            '[role="main"]': [FakeElement(text="Nintendo Switch OLED\n$320\nListed today in Sydney, NSW")],
            '[role="main"] h1': [FakeElement(text="Nintendo Switch OLED")],
        },
    )
    context = FakeContext(page)
    pw = FakePlaywright(context)
    client = FBMarketplaceClient(_make_settings(tmp_path), playwright_factory=lambda: pw, action_delay=(0.0, 0.0))

    await asyncio.gather(
        client.fetch_marketplace_listing("https://www.facebook.com/marketplace/item/555666777/"),
        client.publish_listing(_make_draft()),
        client.poll_marketplace_messages(),
    )

    goto_events = [ev[0] for ev in page.events if ev[0] in ("goto_start", "goto_end")]
    assert len(goto_events) >= 6
    for i in range(0, len(goto_events), 2):
        assert goto_events[i : i + 2] == ["goto_start", "goto_end"]



@pytest.mark.asyncio
async def test_check_session_requires_cookie_and_no_login_modal(tmp_path: Path) -> None:
    # Missing c_user cookie -> False even if page URL looks ok
    no_cookie_page = FakePage(goto_url="https://www.facebook.com/marketplace/create/item")
    client_no_cookie = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(no_cookie_page, cookies=[])),
        action_delay=(0.0, 0.0),
    )
    assert await client_no_cookie.check_session() is False

    # Has c_user cookie but "See more on Facebook" modal is visible -> False
    modal_page = FakePage(
        goto_url="https://www.facebook.com/marketplace/create/item",
        login_modal_visible=True,
    )
    client_modal = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(modal_page)),
        action_delay=(0.0, 0.0),
    )
    assert await client_modal.check_session() is False


@pytest.mark.asyncio
async def test_login_interactive_verifies_c_user_xs_and_marketplace_page(tmp_path: Path) -> None:
    # Success: both c_user & xs exist and Marketplace create page loads cleanly
    ok_page = FakePage(goto_url="__echo__")
    ok_ctx = FakeContext(ok_page, cookies=[{"name": "c_user", "value": "10001"}, {"name": "xs", "value": "secret"}])
    ok_pw = FakePlaywright(ok_ctx)
    client = FBMarketplaceClient(_make_settings(tmp_path), playwright_factory=lambda: ok_pw, action_delay=(0.0, 0.0))

    assert await client.login_interactive(timeout_sec=1, poll_interval_sec=0.01) is True
    assert ok_ctx.closed is True
    assert ok_pw.stopped is True
    assert ("goto_end", "https://www.facebook.com/marketplace/create/item") in ok_page.events

    # Missing xs cookie (only c_user present) -> must NOT return True prematurely
    no_xs_page = FakePage(goto_url="__echo__")
    no_xs_ctx = FakeContext(no_xs_page, cookies=[{"name": "c_user", "value": "10001"}])
    no_xs_pw = FakePlaywright(no_xs_ctx)
    client_no_xs = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: no_xs_pw,
        action_delay=(0.0, 0.0),
    )
    assert await client_no_xs.login_interactive(timeout_sec=0.03, poll_interval_sec=0.01) is False
    assert no_xs_ctx.closed is True
    assert no_xs_pw.stopped is True

    # Marketplace create page shows "See more on Facebook" modal -> returns False and flushes context
    modal_page = FakePage(goto_url="__echo__", modal_on_url_substr="/marketplace/create/item")
    modal_ctx = FakeContext(modal_page, cookies=[{"name": "c_user", "value": "10001"}, {"name": "xs", "value": "secret"}])
    modal_pw = FakePlaywright(modal_ctx)
    client_modal = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: modal_pw,
        action_delay=(0.0, 0.0),
    )
    assert await client_modal.login_interactive(timeout_sec=1, poll_interval_sec=0.01) is False
    assert modal_ctx.closed is True
    assert modal_pw.stopped is True

    # Post-login Marketplace navigation error -> returns False (never True) and flushes context
    err_page = FakePage(goto_url="__echo__", goto_error_on_substr="/marketplace/create/item")
    err_ctx = FakeContext(err_page, cookies=[{"name": "c_user", "value": "10001"}, {"name": "xs", "value": "secret"}])
    err_pw = FakePlaywright(err_ctx)
    client_err = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: err_pw,
        action_delay=(0.0, 0.0),
    )
    assert await client_err.login_interactive(timeout_sec=1, poll_interval_sec=0.01) is False
    assert err_ctx.closed is True
    assert err_pw.stopped is True


@pytest.mark.asyncio
async def test_publish_and_fetch_detect_see_more_login_modal(tmp_path: Path) -> None:
    modal_page = FakePage(goto_url="__echo__", login_modal_visible=True)
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(modal_page)),
        action_delay=(0.0, 0.0),
    )

    pub_res = await client.publish_listing(_make_draft())
    assert pub_res.success is False
    assert pub_res.error is not None
    assert "login modal" in pub_res.error.lower()
    assert pub_res.screenshot_path is not None
    assert Path(pub_res.screenshot_path).exists()

    scraped = await client.fetch_marketplace_listing("https://www.facebook.com/marketplace/item/123456/")
    assert scraped.error is not None
    assert "login modal" in scraped.error.lower()


@pytest.mark.asyncio
async def test_login_interactive_saves_storage_state_with_0600_permissions(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    ok_page = FakePage(goto_url="__echo__")
    ok_ctx = FakeContext(
        ok_page,
        cookies=[{"name": "c_user", "value": "10001"}, {"name": "xs", "value": "secret-xs"}],
    )
    client = FBMarketplaceClient(settings, playwright_factory=lambda: FakePlaywright(ok_ctx), action_delay=(0.0, 0.0))

    assert client.storage_state_path == settings.data_dir / "fb_storage_state.json"
    assert await client.login_interactive(timeout_sec=1, poll_interval_sec=0.01) is True

    state_file = client.storage_state_path
    assert state_file.exists()
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    cookie_names = {c["name"] for c in saved["cookies"]}
    assert {"c_user", "xs"}.issubset(cookie_names)

    # Context mock without storage_state() method still succeeds gracefully
    class MinimalContext:
        def __init__(self, page: FakePage) -> None:
            self.pages = [page]
            self.closed = False

        async def cookies(self, url: str = "") -> list[dict[str, str]]:
            return [{"name": "c_user", "value": "10001"}, {"name": "xs", "value": "secret-xs"}]

        async def close(self) -> None:
            self.closed = True

    minimal_ctx = MinimalContext(FakePage(goto_url="__echo__"))
    client_minimal = FBMarketplaceClient(
        _make_settings(tmp_path / "minimal"),
        playwright_factory=lambda: FakePlaywright(minimal_ctx),  # type: ignore[arg-type]
        action_delay=(0.0, 0.0),
    )
    assert await client_minimal.login_interactive(timeout_sec=1, poll_interval_sec=0.01) is True
    assert not client_minimal.storage_state_path.exists()


@pytest.mark.asyncio
async def test_ensure_context_restores_cookies_from_storage_state_when_profile_empty(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    backup_path = settings.data_dir / "fb_storage_state.json"
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    backup_cookies = [
        {"name": "c_user", "value": "10001", "domain": ".facebook.com", "path": "/"},
        {"name": "xs", "value": "restored-xs", "domain": ".facebook.com", "path": "/"},
    ]
    backup_path.write_text(json.dumps({"cookies": backup_cookies, "origins": []}), encoding="utf-8")

    # Simulate profile launching with empty cookies
    page = FakePage(goto_url="https://www.facebook.com/marketplace/create/item")
    empty_ctx = FakeContext(page, cookies=[])
    client = FBMarketplaceClient(settings, playwright_factory=lambda: FakePlaywright(empty_ctx), action_delay=(0.0, 0.0))

    assert await client.check_session() is True
    assert len(empty_ctx.added_cookies_calls) == 1
    assert empty_ctx.added_cookies_calls[0] == backup_cookies

    # When profile already has auth cookies, backup is NOT re-injected
    already_authed_ctx = FakeContext(FakePage(goto_url="https://www.facebook.com/marketplace/create/item"))
    client2 = FBMarketplaceClient(
        settings,
        playwright_factory=lambda: FakePlaywright(already_authed_ctx),
        action_delay=(0.0, 0.0),
    )
    assert await client2.check_session() is True
    assert already_authed_ctx.added_cookies_calls == []


@pytest.mark.asyncio
async def test_fetch_my_listings_scrapes_active_dedupes_and_skips_sold(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    cards = [
        FakeElement(
            text="Sony WH-1000XM5 Headphones\n$350\nActive",
            attrs={"href": "/marketplace/item/111222333/?ref=selling_tab"},
        ),
        # Duplicate of first item with different query string -> must be deduped
        FakeElement(
            text="Sony WH-1000XM5 Headphones\n$350\nActive",
            attrs={"href": "https://www.facebook.com/marketplace/item/111222333/"},
        ),
        FakeElement(
            text="A$1,250\nMacBook Pro 14\nListed 3 days ago",
            attrs={"href": "/marketplace/item/444555666/"},
        ),
        FakeElement(
            text="IKEA Desk\n$120\nSold",
            attrs={"href": "/marketplace/item/777888999/"},
        ),
        FakeElement(
            text="Old Lamp\n$25\nOut of stock",
            attrs={"href": "/marketplace/item/000111222/"},
        ),
        FakeElement(
            text="Free Moving Boxes\nFree",
            attrs={"href": "/marketplace/item/333444555/"},
        ),
    ]
    page = FakePage(
        goto_url="__echo__",
        selector_elements={'[role="main"] a[href*="/marketplace/item/"]': cards},
    )
    client = FBMarketplaceClient(
        settings,
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )

    items = await client.fetch_my_listings()
    assert ("goto_end", "https://www.facebook.com/marketplace/you/selling") in page.events
    assert len(items) == 3
    assert items[0] == {
        "title": "Sony WH-1000XM5 Headphones",
        "price": 350,
        "listing_url": "https://www.facebook.com/marketplace/item/111222333/",
        "currency": settings.currency,
        "location": settings.default_location,
        "listed_at": None,
    }
    assert items[1]["title"] == "MacBook Pro 14"
    assert items[1]["price"] == 1250
    assert items[1]["listing_url"] == "https://www.facebook.com/marketplace/item/444555666/"
    assert items[1]["currency"] == settings.currency
    assert items[1]["location"] == settings.default_location
    assert items[1]["listed_at"] is not None
    listed_dt = datetime.fromisoformat(items[1]["listed_at"])
    assert 2 <= (datetime.now(timezone.utc) - listed_dt).days <= 3
    assert items[2] == {
        "title": "Free Moving Boxes",
        "price": 0,
        "listing_url": "https://www.facebook.com/marketplace/item/333444555/",
        "currency": settings.currency,
        "location": settings.default_location,
        "listed_at": None,
    }


@pytest.mark.asyncio
async def test_fetch_my_listings_raises_auth_error_when_logged_out(tmp_path: Path) -> None:
    # Missing auth cookies
    no_cookie_client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(FakePage(goto_url="__echo__"), cookies=[])),
        action_delay=(0.0, 0.0),
    )
    with pytest.raises(FacebookAuthError, match=r"\./start\.sh --login"):
        await no_cookie_client.fetch_my_listings()

    # Login redirect
    login_page = FakePage(goto_url="https://www.facebook.com/login/?next=marketplace")
    login_client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(login_page)),
        action_delay=(0.0, 0.0),
    )
    with pytest.raises(FacebookAuthError, match="logged out"):
        await login_client.fetch_my_listings()

    # Login modal visible
    modal_page = FakePage(goto_url="__echo__", login_modal_visible=True)
    modal_client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(modal_page)),
        action_delay=(0.0, 0.0),
    )
    with pytest.raises(FacebookAuthError, match="login modal"):
        await modal_client.fetch_my_listings()


@pytest.mark.asyncio
async def test_fetch_my_listings_parses_modern_aria_button_cards_and_skips_oos_sold_draft(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    buttons = [
        # Action / UI chrome buttons that must be ignored
        FakeElement(attrs={"aria-label": "Dismiss Keep your listings up to date card"}),
        FakeElement(attrs={"aria-label": "Mark as out of stock Balenciaga Boots"}),
        FakeElement(attrs={"aria-label": "Share Balenciaga Boots"}),
        FakeElement(attrs={"aria-label": "More options for Balenciaga Boots"}),
        FakeElement(attrs={"aria-label": "The number of times that people viewed the details page"}),
        # Active discounted listing (must pick AU$350, not original price AU$390)
        FakeElement(
            text="Balenciaga Boots – EU 39\nAU$350AU$390\nIn stock\n· Listed on 03/12",
            attrs={
                "aria-label": (
                    "Balenciaga Boots – EU 39, AU$350, original price AU$390, "
                    "In stock, Listed on 03/12, Listed on Marketplace, 4 clicks on listing"
                )
            },
        ),
        # Duplicate card -> deduped
        FakeElement(
            text="Balenciaga Boots – EU 39\nAU$350AU$390\nIn stock",
            attrs={
                "aria-label": (
                    "Balenciaga Boots – EU 39, AU$350, original price AU$390, "
                    "In stock, Listed on 03/12, Listed on Marketplace, 4 clicks on listing"
                )
            },
        ),
        # Title containing commas (must preserve full title before price)
        FakeElement(
            attrs={
                "aria-label": (
                    "Brand New, No Box - Air Jordan One Take 4, AU$1,250, original price AU$1,500, "
                    "In stock, Listed on 15/11, Listed on Marketplace, 8 clicks on listing"
                )
            }
        ),
        # "Active" status label instead of "In stock"
        FakeElement(
            attrs={
                "aria-label": (
                    "iPhone 6S Plus for parts (iCloud locked), AU$20, original price AU$40, "
                    "Active, Listed on 20/09, Listed on Marketplace, 108 clicks on listing"
                )
            }
        ),
        # Out of Stock -> skipped
        FakeElement(
            attrs={
                "aria-label": (
                    "Xiaomi Smart Band 10, AU$30, Out of Stock, Listed on 09/11, "
                    "Listed on Marketplace, 1 click on listing"
                )
            }
        ),
        # Sold -> skipped
        FakeElement(
            attrs={
                "aria-label": (
                    "Workstation ThinkPad P1 (i9, 64GB RAM), AU$1,900, original price AU$2,250, "
                    "Sold, Listed on 04/10, Listed on Marketplace, 0 clicks on listing"
                )
            }
        ),
        # Draft -> skipped
        FakeElement(
            attrs={
                "aria-label": "Unfinished Listing, AU$50, Draft, Listed on 01/12, Listed on Marketplace"
            }
        ),
    ]
    page = FakePage(
        goto_url="__echo__",
        selector_elements={'[role="main"] [role="button"][aria-label]': buttons},
    )
    client = FBMarketplaceClient(
        settings,
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )

    items = await client.fetch_my_listings()
    assert items == [
        {
            "title": "Balenciaga Boots – EU 39",
            "price": 350,
            "listing_url": "",
            "currency": settings.currency,
            "location": settings.default_location,
            "listed_at": _parse_listed_at("Listed on 03/12"),
        },
        {
            "title": "Brand New, No Box - Air Jordan One Take 4",
            "price": 1250,
            "listing_url": "",
            "currency": settings.currency,
            "location": settings.default_location,
            "listed_at": _parse_listed_at("Listed on 15/11"),
        },
        {
            "title": "iPhone 6S Plus for parts (iCloud locked)",
            "price": 20,
            "listing_url": "",
            "currency": settings.currency,
            "location": settings.default_location,
            "listed_at": _parse_listed_at("Listed on 20/09"),
        },
    ]


@pytest.mark.asyncio
async def test_poll_marketplace_messages_opens_messenger_marketplace_folder_and_filters_noise(
    tmp_path: Path,
) -> None:
    class FolderAwarePage(FakePage):
        def __init__(self) -> None:
            super().__init__(goto_url="__echo__")
            self.folder_opened = False
            self.scroll_calls = 0

        async def wait_for_selector(self, selector: str, timeout: int = 10000) -> None:
            return None

        def locator(self, selector: str) -> Any:
            if 'has-text("Marketplace")' in selector:
                class _FolderBtn(FakeLocator):
                    async def evaluate(self, script: str) -> None:
                        self.page.folder_opened = True

                return _FolderBtn("marketplace_folder_btn", self, visible=True, count_val=1)
            return super().locator(selector)

        async def evaluate(self, script: str) -> Any:
            if "document.querySelectorAll('a[href*=\"/t/\"]')" in script:
                if self.scroll_calls == 0:
                    return [
                        {
                            "href": "/messages/t/1544729521038624/",
                            "text": "Jordan · Keychrone Keyboard (Needs Repair)\nUnread message:\nHi, is this still available?\n·\n4h",
                            "visible": True,
                        },
                        {
                            "href": "/messages/t/30219431700994221/",
                            "text": "Max · Bike\nTo help identify and reduce scams and fraud, keep chats here.\n·\n18h",
                            "visible": True,
                        },
                        {
                            "href": "/messages/t/1451396223818339/",
                            "text": "Valentina · Bike\nYou: Yes still available\n·\n1d",
                            "visible": True,
                        },
                        {
                            "href": "/messages/e2ee/t/7693517370712053/",
                            "text": "Friend\nMessage not restored\n·\n2d",
                            "visible": True,
                        },
                    ]
                return [
                    {
                        "href": "/messages/t/1456813650848148/",
                        "text": "Van · Sony Headphone\nCan I pick up today?\n·\n2d",
                        "visible": True,
                    },
                    {
                        "href": "/messages/t/9999999999999999/",
                        "text": "Hidden Thread · Bike\nShould not be returned\n·\n3d",
                        "visible": False,
                    },
                ]
            if "el.scrollTop" in script:
                self.scroll_calls += 1
                return self.scroll_calls == 1
            return None

    page = FolderAwarePage()
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )

    messages = await client.poll_marketplace_messages()
    assert len(messages) == 2
    assert messages[0].thread_id == "1544729521038624"
    assert messages[0].buyer_name == "Jordan"
    assert messages[0].listing_title == "Keychrone Keyboard (Needs Repair)"
    assert messages[0].message_text == "Hi, is this still available?"

    assert messages[1].thread_id == "1456813650848148"
    assert messages[1].buyer_name == "Van"
    assert messages[1].listing_title == "Sony Headphone"
    assert messages[1].message_text == "Can I pick up today?"


@pytest.mark.asyncio
async def test_poll_marketplace_messages_falls_back_to_marketplace_inbox_buttons(tmp_path: Path) -> None:
    inbox_buttons = [
        FakeElement(text="Unread\nJordan\n· Keychrone Keyboard (Needs Repair)\nHi, would you take $20?\n3h"),
        FakeElement(text="Max\n· Bike\nTo help identify and reduce scams and fraud\n1d"),
        FakeElement(text="Valentina\n· Bike\nYou: Still available\n1d"),
    ]
    page = FakePage(
        goto_url="__echo__",
        selector_elements={'[role="main"] [role="button"]': inbox_buttons},
    )
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )

    messages = await client.poll_marketplace_messages()
    assert len(messages) == 1
    assert messages[0].thread_id.startswith("mkt_")
    assert messages[0].buyer_name == "Jordan"
    assert messages[0].listing_title == "Keychrone Keyboard (Needs Repair)"
    assert messages[0].message_text == "Hi, would you take $20?"


def test_resolve_category_candidates_and_suburb_fallback() -> None:
    bag_cats = _resolve_category_candidates("Clothing & Accessories", "Brown Leather Tote Bag")
    assert bag_cats[0] == "Bags & luggage"
    assert bag_cats[-1] == "Miscellaneous"

    elec_cats = _resolve_category_candidates("Electronics", "ThinkPad X270")
    assert "Electronics & computers" in elec_cats
    assert elec_cats[-1] == "Miscellaneous"

    phone_cats = _resolve_category_candidates("Electronics", "iPhone 13 mini 128GB")
    assert phone_cats[0] == "Mobile phones"

    assert _extract_suburb_fallback("123 Example St, Carlton VIC 3053") == "Carlton"
    assert _extract_suburb_fallback("Sydney, NSW") == "Sydney"
    assert _extract_suburb_fallback("Carlton") is None


@pytest.mark.asyncio
async def test_publish_expands_more_details_and_selects_dialog_category(tmp_path: Path) -> None:
    """Verify FB AU create form: Category dialog buttons + collapsed 'More details' for Description & Location."""

    class DialogButtonListLocator:
        def __init__(self, page: Any, items: list[str], pattern: re.Pattern | None = None) -> None:
            self._page = page
            self._items = items
            self._pattern = pattern

        async def count(self) -> int:
            if not self._page.category_dialog_open:
                return 0
            return len(self._matched())

        def _matched(self) -> list[str]:
            if self._pattern is None:
                return list(self._items)
            return [item for item in self._items if self._pattern.search(item)]

        def filter(self, has_text: Any = None) -> DialogButtonListLocator:
            pat = has_text if isinstance(has_text, re.Pattern) else re.compile(re.escape(str(has_text)), re.IGNORECASE)
            return DialogButtonListLocator(self._page, self._items, pat)

        @property
        def first(self) -> DialogButtonListLocator:
            return self

        async def is_visible(self, timeout: int = 3000) -> bool:
            return self._page.category_dialog_open and len(self._matched()) > 0

        async def click(self) -> None:
            matched = self._matched()
            assert matched, "No matching dialog button"
            self._page.selected_category = matched[0]
            self._page.category_dialog_open = False
            self._page.events.append(("click", f"dialog_category:{matched[0]}"))

    class CollapsibleCreatePage(FakePage):
        def __init__(self) -> None:
            super().__init__()
            self.more_details_expanded = False
            self.category_dialog_open = False
            self.selected_category: str | None = None
            self.category_buttons = [
                "Tools",
                "Furniture",
                "Bags & luggage\nDelivery available",
                "Women's clothing & shoes\nDelivery available",
                "Electronics & computers\nDelivery available",
                "Miscellaneous",
            ]
            self.location_query: str = ""

        def locator(self, selector: str) -> Any:
            if selector == 'label[role="combobox"]:has-text("Category")':
                page = self

                class _CatTrigger(FakeLocator):
                    async def click(self) -> None:
                        page.category_dialog_open = True
                        page.events.append(("click", "category_trigger"))

                return _CatTrigger("category_trigger", self, visible=True)

            if selector == '[role="dialog"] [role="button"]':
                return DialogButtonListLocator(self, self.category_buttons)

            if selector == '[role="button"]:has-text("More details")':
                page = self

                class _MoreDetailsBtn(FakeLocator):
                    async def get_attribute(self, name: str) -> str | None:
                        if name == "aria-expanded":
                            return "true" if page.more_details_expanded else "false"
                        return None

                    async def click(self) -> None:
                        page.more_details_expanded = True
                        page.events.append(("click", "more_details"))

                return _MoreDetailsBtn("more_details", self, visible=True)

            if selector == 'label:has-text("Description") textarea':
                return FakeLocator("description_textarea", self, visible=self.more_details_expanded)

            if selector == 'input[aria-label="Location"]':
                page = self

                class _LocationInput(FakeLocator):
                    async def fill(self, value: str) -> None:
                        page.location_query = value
                        page.events.append(("fill", "location_input", value))

                return _LocationInput("location_input", self, visible=self.more_details_expanded)

            return super().locator(selector)

        def get_by_label(self, label: Any) -> FakeLocator:
            label_str = label.pattern if isinstance(label, re.Pattern) else str(label)
            if "description" in label_str.lower() or "location" in label_str.lower():
                return FakeLocator(f"label:{label_str}", self, visible=self.more_details_expanded)
            return super().get_by_label(label)

        def get_by_role(self, role: str, name: Any = None) -> FakeLocator:
            name_str = name.pattern if isinstance(name, re.Pattern) else str(name or "")
            if role == "option":
                # Category dialog has NO role="option"; Location only shows suggestions for suburb ("Carlton")
                if self.category_dialog_open:
                    return FakeLocator(f"option:{name_str}", self, visible=False)
                if self.location_query and self.location_query.lower() != "footscray":
                    return FakeLocator(f"option:{name_str}", self, visible=False)
            if role in ("menuitem", "menuitemradio") and self.category_dialog_open:
                return FakeLocator(f"{role}:{name_str}", self, visible=False)
            if role == "textbox" and "description" in name_str.lower():
                return FakeLocator(f"textbox:{name_str}", self, visible=self.more_details_expanded)
            return super().get_by_role(role, name=name)

    page = CollapsibleCreatePage()
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )
    draft = ListingDraft(
        title="Brown Leather Tote Bag",
        price=120,
        currency="AUD",
        category="Clothing & Accessories",
        condition="Used - Good",
        description="Selling my B&B tote bag. Cash or PayID both work.\nPick up: 123 Example St, Carlton VIC 3053",
        location="123 Example St, Carlton VIC 3053",
        photo_paths=["/tmp/bag1.jpg"],
    )

    result = await client.publish_listing(draft)
    assert result.success is True
    assert page.selected_category == "Bags & luggage\nDelivery available"
    assert page.more_details_expanded is True
    assert ("fill", "description_textarea", draft.description) in page.events
    assert ("fill", "location_input", "123 Example St, Carlton VIC 3053") in page.events
    assert ("fill", "location_input", "Carlton") in page.events


@pytest.mark.asyncio
async def test_fill_location_waits_for_async_suggestion_and_closes_listbox(tmp_path: Path) -> None:
    """_fill_location must wait for delayed GraphQL suggestions via wait_for and verify listbox closes."""

    class DelayedLocationPage(FakePage):
        def __init__(self) -> None:
            super().__init__()
            self.location_query = ""
            self.listbox_open = False
            self.wait_for_calls: list[tuple[str, int]] = []

        def locator(self, selector: str) -> Any:
            page = self
            if selector == 'input[aria-label="Location"]':
                class _LocInput(FakeLocator):
                    async def fill(self, value: str) -> None:
                        page.location_query = value
                        # Simulate GraphQL delay: listbox is NOT immediately open on fill()
                        page.listbox_open = False
                        page.events.append(("fill", "location_input", value))

                return _LocInput("location_input", self, visible=True)

            if "ul[role=\"listbox\"] li[role=\"option\"]" in selector:
                class _DelayedOption(FakeLocator):
                    async def wait_for(self, state: str = "visible", timeout: int = 3000) -> None:
                        page.wait_for_calls.append((state, timeout))
                        if state == "visible" and page.location_query.lower() == "carlton":
                            page.listbox_open = True
                            return
                        raise TimeoutError("no suggestion")

                    async def is_visible(self, timeout: int = 3000) -> bool:
                        return page.listbox_open

                    async def click(self) -> None:
                        page.listbox_open = False
                        page.events.append(("click", "location_option:Carlton, Victoria, Australia"))

                return _DelayedOption("location_option", self, visible=False)

            if selector == 'ul[role="listbox"], [role="listbox"]':
                class _Listbox(FakeLocator):
                    async def wait_for(self, state: str = "hidden", timeout: int = 1500) -> None:
                        if state == "hidden" and not page.listbox_open:
                            return
                        raise TimeoutError("still open")

                    async def is_visible(self, timeout: int = 300) -> bool:
                        return page.listbox_open

                return _Listbox("location_listbox", self, visible=self.listbox_open)

            return super().locator(selector)

        def get_by_role(self, role: str, name: Any = None) -> FakeLocator:
            if role == "option":
                return FakeLocator("option:none", self, visible=False)
            return super().get_by_role(role, name=name)

    page = DelayedLocationPage()
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )

    await client._fill_location(page, "123 Example St, Carlton VIC 3053")

    assert ("fill", "location_input", "123 Example St, Carlton VIC 3053") in page.events
    assert ("fill", "location_input", "Carlton") in page.events
    assert ("click", "location_option:Carlton, Victoria, Australia") in page.events
    assert page.listbox_open is False
    assert any(state == "visible" and timeout >= 4000 for state, timeout in page.wait_for_calls)


@pytest.mark.asyncio
async def test_fill_location_keyboard_fallback_when_click_leaves_listbox_open(tmp_path: Path) -> None:
    """If clicking a suggestion does not close the listbox, _fill_location falls back to ArrowDown + Enter."""

    class StickyListboxPage(FakePage):
        def __init__(self) -> None:
            super().__init__()
            self.listbox_open = False
            self.keyboard = _FallbackKeyboard(self)

        def locator(self, selector: str) -> Any:
            page = self
            if selector == 'input[aria-label="Location"]':
                class _LocInput(FakeLocator):
                    async def fill(self, value: str) -> None:
                        page.listbox_open = True
                        page.events.append(("fill", "location_input", value))

                return _LocInput("location_input", self, visible=True)

            if "ul[role=\"listbox\"] li[role=\"option\"]" in selector:
                class _StickyOption(FakeLocator):
                    async def wait_for(self, state: str = "visible", timeout: int = 3000) -> None:
                        if state == "visible" and page.listbox_open:
                            return
                        raise TimeoutError("not visible")

                    async def click(self) -> None:
                        # Direct click fails to close the popup
                        page.events.append(("click", "location_option_unclosed"))

                return _StickyOption("location_option", self, visible=True)

            if selector == 'ul[role="listbox"], [role="listbox"]':
                class _Listbox(FakeLocator):
                    async def wait_for(self, state: str = "hidden", timeout: int = 1500) -> None:
                        if state == "hidden" and not page.listbox_open:
                            return
                        raise TimeoutError("still open")

                    async def is_visible(self, timeout: int = 300) -> bool:
                        return page.listbox_open

                return _Listbox("location_listbox", self, visible=self.listbox_open)

            return super().locator(selector)

    class _FallbackKeyboard(FakeKeyboard):
        async def press(self, key: str) -> None:
            await super().press(key)
            if key == "Enter":
                self.page.listbox_open = False

    page = StickyListboxPage()
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )

    await client._fill_location(page, "Carlton")

    assert ("click", "location_option_unclosed") in page.events
    assert ("press", "ArrowDown") in page.events
    assert ("press", "Enter") in page.events
    assert page.listbox_open is False


@pytest.mark.asyncio
async def test_click_action_button_waits_for_next_enabled_and_fails_clearly_when_disabled(tmp_path: Path) -> None:
    """_click_action_button should wait briefly for aria-disabled to clear, or raise a clear diagnostic error."""

    class NextStatePage(FakePage):
        def __init__(self, disabled_checks: list[str | None], listbox_open: bool = False) -> None:
            super().__init__()
            self._disabled_checks = list(disabled_checks)
            self._listbox_open = listbox_open

        async def evaluate(self, script: str, *args: Any) -> Any:
            return ["Location (invalid)"] if self._listbox_open else []

        def locator(self, selector: str) -> Any:
            if selector == 'ul[role="listbox"], [role="listbox"]':
                return FakeLocator("listbox", self, visible=self._listbox_open)
            return super().locator(selector)

        def get_by_role(self, role: str, name: Any = None) -> FakeLocator:
            name_str = name.pattern.strip("^$") if isinstance(name, re.Pattern) else str(name or "")
            if role == "button" and name_str.lower() == "next":
                page = self

                class _NextBtn(FakeLocator):
                    async def get_attribute(self, attr: str) -> str | None:
                        if attr == "aria-disabled":
                            if len(page._disabled_checks) > 1:
                                return page._disabled_checks.pop(0)
                            return page._disabled_checks[0]
                        return None

                return _NextBtn("button:Next", self, visible=True)
            return super().get_by_role(role, name=name)

    # Case 1: Next transitions from aria-disabled="true" -> None (enabled) and gets clicked
    enabling_page = NextStatePage(disabled_checks=["true", "true", None])
    client_ok = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(enabling_page)),
        action_delay=(0.0, 0.0),
    )
    assert await client_ok._click_action_button(enabling_page, "Next", required=False) is True
    assert ("click", "button:Next") in enabling_page.events

    # Case 2: Next stays aria-disabled="true" -> raises clear diagnostic error instead of hanging on click()
    disabled_page = NextStatePage(disabled_checks=["true"], listbox_open=True)
    client_fail = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(disabled_page)),
        action_delay=(0.0, 0.0),
    )
    with pytest.raises(RuntimeError, match=r"Next.*disabled.*Location autocomplete dropdown is still open"):
        await client_fail._click_action_button(disabled_page, "Next", required=False)
    assert ("click", "button:Next") not in disabled_page.events


@pytest.mark.asyncio
async def test_fetch_marketplace_listing_resolves_share_url_to_canonical_item(tmp_path: Path) -> None:
    share_url = "https://www.facebook.com/share/1AbCdEfGhI/?mibextid=wwXIfr"
    resolved_url = "https://www.facebook.com/marketplace/item/2272400136958125/?mibextid=wwXIfr"
    main_text = (
        "Filco Minila-R keyboard cherry brown switch\n"
        "AU$150\n"
        "Listed 3 days ago in Melbourne, VIC\n"
        "Details\n"
        "Condition\n"
        "Used – good\n"
        "Wired/Bluetooth keyboard.\n"
        "Pick up only in North Melbourne.\n"
        "Melbourne, VIC · Location is approximate\n"
        "Ads\n"
        "Some Sponsored Ad Copy\n"
        "Seller information\n"
        "Song Genghua\n"
        "Joined Facebook in 2018"
    )
    page = FakePage(
        goto_url=resolved_url,
        selector_elements={
            '[role="main"]': [FakeElement(text=main_text)],
            '[role="main"] h1': [FakeElement(text="Filco Minila-R keyboard cherry brown switch")],
            '[role="main"] img[src*="scontent"]': [
                FakeElement(attrs={"src": "https://scontent.fbcdn.net/v/kb1.jpg"}),
            ],
        },
    )
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )

    scraped = await client.fetch_marketplace_listing(share_url)

    assert scraped.error is None
    assert scraped.url == resolved_url
    assert scraped.title == "Filco Minila-R keyboard cherry brown switch"
    assert scraped.asking_price == 150
    assert scraped.price_text == "AU$150"
    assert scraped.condition == "Used – good"
    assert scraped.location == "Melbourne, VIC"
    assert "Wired/Bluetooth keyboard." in scraped.description
    assert "Pick up only in North Melbourne." in scraped.description
    assert "Some Sponsored Ad Copy" not in scraped.description
    assert scraped.seller_name == "Song Genghua"
    assert scraped.image_urls == ["https://scontent.fbcdn.net/v/kb1.jpg"]


@pytest.mark.asyncio
async def test_fetch_marketplace_listing_share_url_non_marketplace_redirect_errors(tmp_path: Path) -> None:
    share_url = "https://www.facebook.com/share/p/1AbCdEfG/"
    page = FakePage(
        goto_url="https://www.facebook.com/posts/999999/",
        selector_elements={
            '[role="main"]': [FakeElement(text="Just a regular Facebook post")],
        },
    )
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )

    scraped = await client.fetch_marketplace_listing(share_url)

    assert scraped.error is not None
    assert "did not resolve to a marketplace listing" in scraped.error.lower()
    assert scraped.url == "https://www.facebook.com/posts/999999/"


@pytest.mark.parametrize(
    "text,now,expected",
    [
        # AU DD/MM in current year (past or same day)
        (
            "Balenciaga Boots, AU$350, In stock, Listed on 03/12, Listed on Marketplace, 19 clicks",
            datetime(2026, 12, 9, 7, 0, 0, tzinfo=timezone.utc),
            "2026-12-03T00:00:00+00:00",
        ),
        (
            "Listed on 09/12, Listed on Marketplace",
            datetime(2026, 12, 9, 7, 0, 0, tzinfo=timezone.utc),
            "2026-12-09T00:00:00+00:00",
        ),
        # AU DD/MM year rollover when date is in the future relative to now
        (
            "Bike, AU$100, In stock, Listed on 15/11, Listed on Marketplace",
            datetime(2027, 1, 10, 12, 0, 0, tzinfo=timezone.utc),
            "2026-11-15T00:00:00+00:00",
        ),
        # Explicit DD/MM/YYYY and DD/MM/YY
        (
            "Ikea Air Purifier, AU$25, Out of Stock, Listed on 19/12/2025, Listed on Marketplace",
            datetime(2026, 12, 9, 7, 0, 0, tzinfo=timezone.utc),
            "2025-12-19T00:00:00+00:00",
        ),
        (
            "Listed on 04/09/23, Listed on Marketplace",
            datetime(2026, 12, 9, 7, 0, 0, tzinfo=timezone.utc),
            "2023-09-04T00:00:00+00:00",
        ),
        # Relative formats: today / seconds / minutes / hours / yesterday
        (
            "Desk, AU$50, In stock, Listed today, Listed on Marketplace",
            datetime(2026, 12, 9, 10, 30, 0, tzinfo=timezone.utc),
            "2026-12-09T10:30:00+00:00",
        ),
        (
            "Listed a few seconds ago",
            datetime(2026, 12, 9, 10, 30, 0, tzinfo=timezone.utc),
            "2026-12-09T10:30:00+00:00",
        ),
        (
            "Listed 15 minutes ago",
            datetime(2026, 12, 9, 10, 30, 0, tzinfo=timezone.utc),
            "2026-12-09T10:15:00+00:00",
        ),
        (
            "Listed 4 hours ago",
            datetime(2026, 12, 9, 10, 30, 0, tzinfo=timezone.utc),
            "2026-12-09T06:30:00+00:00",
        ),
        (
            "Listed yesterday",
            datetime(2026, 12, 9, 10, 30, 0, tzinfo=timezone.utc),
            "2026-12-08T10:30:00+00:00",
        ),
        # Relative days / weeks / months
        (
            "Listed 3 days ago in Melbourne, VIC",
            datetime(2026, 12, 9, 10, 30, 0, tzinfo=timezone.utc),
            "2026-12-06T10:30:00+00:00",
        ),
        (
            "Listed a week ago",
            datetime(2026, 12, 9, 10, 30, 0, tzinfo=timezone.utc),
            "2026-12-02T10:30:00+00:00",
        ),
        (
            "Listed 2 weeks ago",
            datetime(2026, 12, 9, 10, 30, 0, tzinfo=timezone.utc),
            "2026-11-25T10:30:00+00:00",
        ),
        (
            "Listed a month ago",
            datetime(2026, 12, 9, 10, 30, 0, tzinfo=timezone.utc),
            "2026-11-09T10:30:00+00:00",
        ),
        (
            "Listed 2 months ago",
            datetime(2026, 12, 9, 10, 30, 0, tzinfo=timezone.utc),
            "2026-10-10T10:30:00+00:00",
        ),
        # Non-date "Listed on Marketplace" or invalid date returns None
        (
            "Some Item, AU$50, In stock, Listed on Marketplace, 2 clicks",
            datetime(2026, 12, 9, 10, 30, 0, tzinfo=timezone.utc),
            None,
        ),
        (
            "Listed on 32/13",
            datetime(2026, 12, 9, 10, 30, 0, tzinfo=timezone.utc),
            None,
        ),
        (
            "",
            datetime(2026, 12, 9, 10, 30, 0, tzinfo=timezone.utc),
            None,
        ),
    ],
)
def test_parse_listed_at_formats(text: str, now: datetime, expected: str | None) -> None:
    assert _parse_listed_at(text, now=now) == expected
    assert FBMarketplaceClient._parse_listed_at(text, now=now) == expected


def test_parse_selling_aria_label_includes_listed_at() -> None:
    aria = (
        "Balenciaga Black Leather Stiletto Ankle Boots – EU 39, AU$350, original price AU$390, "
        "In stock, Listed on 03/12, Listed on Marketplace, 19 clicks on listing"
    )
    parsed = FBMarketplaceClient._parse_selling_aria_label(aria)
    assert parsed is not None
    assert parsed["title"] == "Balenciaga Black Leather Stiletto Ankle Boots – EU 39"
    assert parsed["price"] == 350
    assert parsed["status"] == "active"
    assert parsed["listed_at"] == _parse_listed_at("Listed on 03/12")


@pytest.mark.asyncio
async def test_dismiss_messenger_pin_dialog_two_step_skips_hidden_confirm_button(tmp_path: Path) -> None:
    """Regression test: Messenger's E2EE PIN modal opens a 'Continue without restoring?'
    confirmation modal with a hidden + visible 'Don't restore messages' button.
    Dismissing it must click Close -> visible 'Don't restore messages' (never Escape).
    """

    class TwoStepPinPage:
        def __init__(self) -> None:
            self.pin_open = True
            self.confirm_open = False
            self.events: list[str] = []

        async def evaluate(self, script: str, *args: Any) -> Any:
            if "enter your pin" in script.lower() and "return true" in script.lower():
                return self.pin_open
            return False

        def locator(self, selector: str) -> Any:
            page = self

            class _Btn:
                def __init__(self, idx: int, visible: bool, kind: str) -> None:
                    self._idx = idx
                    self._visible = visible
                    self._kind = kind

                async def is_visible(self, timeout: int = 300) -> bool:
                    return self._visible

                async def click(self, force: bool = False, timeout: int = 2000) -> None:
                    page.events.append(f"click:{self._kind}:{self._idx}")
                    if self._kind == "close":
                        page.confirm_open = True
                    elif self._kind == "confirm":
                        page.confirm_open = False
                        page.pin_open = False

            class _Group:
                def __init__(self, items: list[_Btn]) -> None:
                    self._items = items

                async def count(self) -> int:
                    return len(self._items)

                def nth(self, idx: int) -> _Btn:
                    return self._items[idx]

                @property
                def first(self) -> _Btn:
                    return self._items[0]

            if "Don't restore messages" in selector:
                if page.confirm_open:
                    # Mirrors live Messenger DOM: hidden button[0], visible button[1]
                    return _Group([_Btn(0, False, "confirm"), _Btn(1, True, "confirm")])
                return _Group([])
            if "Close" in selector:
                if page.pin_open:
                    return _Group([_Btn(0, True, "close"), _Btn(1, True, "close")])
                return _Group([])
            return _Group([])

    page = TwoStepPinPage()
    client = FBMarketplaceClient(_make_settings(tmp_path), action_delay=(0.0, 0.0))

    assert await client._dismiss_messenger_pin_dialog(page) is True
    assert page.pin_open is False
    assert page.confirm_open is False
    assert page.events == ["click:close:1", "click:confirm:1"]

    # Subsequent call when no PIN dialog is open returns False and clicks nothing
    assert await client._dismiss_messenger_pin_dialog(page) is False
    assert page.events == ["click:close:1", "click:confirm:1"]


@pytest.mark.asyncio
async def test_open_messenger_marketplace_folder_dismisses_late_pin_and_hydrates(tmp_path: Path) -> None:
    """Regression test: a late-mounting PIN modal after clicking Marketplace freezes
    virtualized rows at 4 until dismissed; _open_messenger_marketplace_folder must
    dismiss it during hydration and wait for the full thread list to render.
    """

    class LatePinMarketplacePage:
        def __init__(self) -> None:
            self.clicked_mkt = False
            self.pin_dismiss_calls = 0
            self.eval_polls = 0

        async def evaluate(self, script: str, *args: Any) -> Any:
            if "a[href*=\"/t/\"]" in script:
                self.eval_polls += 1
                # Hydrates to 14 rows once the late PIN modal is dismissed
                return 14 if self.pin_dismiss_calls >= 2 else 4
            return False

        def locator(self, selector: str) -> Any:
            page = self

            class _MktBtn:
                @property
                def first(self) -> Any:
                    return self

                async def count(self) -> int:
                    return 1

                async def evaluate(self, script: str) -> None:
                    page.clicked_mkt = True

            return _MktBtn()

    page = LatePinMarketplacePage()
    client = FBMarketplaceClient(_make_settings(tmp_path), action_delay=(0.0, 0.0))

    async def fake_dismiss(p: Any) -> bool:
        p.pin_dismiss_calls += 1
        # Simulate PIN dialog popping up on the first post-click check
        return p.pin_dismiss_calls == 2

    client._dismiss_messenger_pin_dialog = fake_dismiss  # type: ignore[method-assign]

    opened = await client._open_messenger_marketplace_folder(page)
    assert opened is True
    assert page.clicked_mkt is True
    assert page.pin_dismiss_calls >= 3
    assert page.eval_polls >= 3


@pytest.mark.parametrize(
    "raw_url,expected",
    [
        (
            "https://www.facebook.com/marketplace/item/1223357283512559/",
            "https://www.facebook.com/marketplace/item/1223357283512559/",
        ),
        (
            "https://m.facebook.com/marketplace/item/987654321/?ref=search",
            "https://www.facebook.com/marketplace/item/987654321/",
        ),
        (
            "https://www.facebook.com/ad_center/create/listingad/?entry_point=COMPOSER_REDIRECT&page_id=consumer_ads_identity&target_id=99999999999999999",
            "https://www.facebook.com/marketplace/item/99999999999999999/",
        ),
        (
            "https://www.facebook.com/ad_center/create/listingad/?listing_id=1122334455",
            "https://www.facebook.com/marketplace/item/1122334455/",
        ),
        (
            "https://www.facebook.com/ad_center/create/listingad/?item_id=5544332211",
            "https://www.facebook.com/marketplace/item/5544332211/",
        ),
        (
            "https://www.facebook.com/ad_center/create/listingad/?entry_point=COMPOSER_REDIRECT&page_id=consumer_ads_identity",
            None,
        ),
        ("https://www.facebook.com/marketplace/you/selling", None),
        ("https://www.facebook.com/marketplace/create/item", None),
        ("", None),
        (None, None),
    ],
)
def test_extract_published_listing_url(raw_url: str | None, expected: str | None) -> None:
    assert _extract_published_listing_url(raw_url) == expected


@pytest.mark.asyncio
async def test_publish_listing_normalizes_ad_center_target_id_and_rejects_bare_ad_center(tmp_path: Path) -> None:
    # 1. ad_center redirect with target_id -> normalized to canonical /marketplace/item/<digits>/
    page_with_id = FakePage(
        post_publish_url=(
            "https://www.facebook.com/ad_center/create/listingad/"
            "?entry_point=COMPOSER_REDIRECT&page_id=consumer_ads_identity&target_id=99999999999999999"
        )
    )
    client_with_id = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page_with_id)),
        action_delay=(0.0, 0.0),
    )
    res1 = await client_with_id.publish_listing(_make_draft())
    assert res1.success is True
    assert res1.listing_url == "https://www.facebook.com/marketplace/item/99999999999999999/"

    # 2. ad_center redirect without any numeric listing/item/target ID -> None (never returns ad_center)
    page_bare_ad = FakePage(
        post_publish_url="https://www.facebook.com/ad_center/create/listingad/?entry_point=COMPOSER_REDIRECT"
    )
    client_bare_ad = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page_bare_ad)),
        action_delay=(0.0, 0.0),
    )
    res2 = await client_bare_ad.publish_listing(_make_draft())
    assert res2.success is True
    assert res2.listing_url is None


def test_extract_listing_urls_from_text_skips_sold_and_handles_ndjson() -> None:
    payload = "\n".join(
        [
            'for (;;);{"data":{"node":{"__typename":"GroupCommerceProductItem","id":"2367856914067392","marketplace_listing_title":"Bike","is_sold":false,"is_live":true}}}',
            '{"data":{"node":{"__typename":"GroupCommerceProductItem","id":"4096606277263298","marketplace_listing_title":"Bike","is_sold":true,"is_live":true}}}',
            '{"data":{"node":{"__typename":"GroupCommerceProductItem","id":"1694134612069191","marketplace_listing_title":"Heater","is_sold":false,"is_live":true}}}',
            '{"data":{"node":{"__typename":"GroupCommerceProductItem","id":"9999999999999999","marketplace_listing_title":"Draft Item","is_sold":false,"is_live":false}}}',
        ]
    )
    url_map: dict[str, str] = {}
    _extract_listing_urls_from_text(payload, url_map)
    assert url_map == {
        "bike": "https://www.facebook.com/marketplace/item/2367856914067392/",
        "heater": "https://www.facebook.com/marketplace/item/1694134612069191/",
    }


@pytest.mark.asyncio
async def test_fetch_my_listings_maps_urls_from_script_and_graphql(tmp_path: Path) -> None:
    """Strategy 2 button cards receive real /marketplace/item/<id>/ URLs from SSR JSON & GraphQL."""

    class _FakeResponse:
        def __init__(self, url: str, body: str) -> None:
            self.url = url
            self._body = body

        async def text(self) -> str:
            return self._body

    class SellingJsonPage(FakePage):
        def __init__(self) -> None:
            super().__init__(
                goto_url="https://www.facebook.com/marketplace/you/selling",
                selector_elements={
                    '[role="main"] [role="button"][aria-label]': [
                        FakeElement(
                            text="Brown Leather Tote Bag\nAU$120\nIn stock · Listed today",
                            attrs={
                                "aria-label": "Brown Leather Tote Bag, AU$120, In stock, Listed today, Listed on Marketplace"
                            },
                        ),
                        FakeElement(
                            text="Bike\nAU$100\nIn stock · Listed on 14/11",
                            attrs={"aria-label": "Bike, AU$100, In stock, Listed on 14/11, Listed on Marketplace"},
                        ),
                        FakeElement(
                            text="Heater\nAU$40\nIn stock · Listed on 08/11",
                            attrs={"aria-label": "Heater, AU$40, In stock, Listed on 08/11, Listed on Marketplace"},
                        ),
                    ]
                },
            )
            self._listeners: dict[str, list[Any]] = {}

        def on(self, event: str, handler: Any) -> None:
            self._listeners.setdefault(event, []).append(handler)

        def remove_listener(self, event: str, handler: Any) -> None:
            if event in self._listeners and handler in self._listeners[event]:
                self._listeners[event].remove(handler)

        async def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 30000) -> None:
            await super().goto(url, wait_until=wait_until, timeout=timeout)
            gql_body = "\n".join(
                [
                    json.dumps(
                        {
                            "data": {
                                "item": {
                                    "__typename": "GroupCommerceProductItem",
                                    "id": "1694134612069191",
                                    "marketplace_listing_title": "Heater",
                                    "is_sold": False,
                                    "is_live": True,
                                }
                            }
                        }
                    ),
                    # Older sold Bike must NOT overwrite active Bike from <script>
                    json.dumps(
                        {
                            "data": {
                                "item": {
                                    "__typename": "GroupCommerceProductItem",
                                    "id": "4096606277263298",
                                    "marketplace_listing_title": "Bike",
                                    "is_sold": True,
                                    "is_live": True,
                                }
                            }
                        }
                    ),
                ]
            )
            resp = _FakeResponse("https://www.facebook.com/api/graphql/", gql_body)
            for handler in list(self._listeners.get("response", [])):
                handler(resp)

        async def evaluate(self, script: str, *args: Any) -> Any:
            if "script[type=\"application/json\"]" in script:
                return [
                    json.dumps(
                        {
                            "items": [
                                {
                                    "id": "1223357283512559",
                                    "marketplace_listing_title": "Brown Leather Tote Bag",
                                    "is_sold": False,
                                },
                                {
                                    "__typename": "GroupCommerceProductItem",
                                    "id": "2367856914067392",
                                    "marketplace_listing_title": "Bike",
                                    "is_sold": False,
                                    "is_live": True,
                                },
                            ]
                        }
                    )
                ]
            return 3

    page = SellingJsonPage()
    client = FBMarketplaceClient(
        _make_settings(tmp_path),
        playwright_factory=lambda: FakePlaywright(FakeContext(page)),
        action_delay=(0.0, 0.0),
    )

    listings = await client.fetch_my_listings()
    by_title = {item["title"]: item for item in listings}

    assert len(listings) == 3
    assert by_title["Brown Leather Tote Bag"]["listing_url"] == "https://www.facebook.com/marketplace/item/1223357283512559/"
    assert by_title["Bike"]["listing_url"] == "https://www.facebook.com/marketplace/item/2367856914067392/"
    assert by_title["Heater"]["listing_url"] == "https://www.facebook.com/marketplace/item/1694134612069191/"
    assert all(item["listed_at"] for item in listings)
    # Listener cleaned up in finally
    assert page._listeners.get("response", []) == []
