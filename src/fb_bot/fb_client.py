"""Facebook Marketplace Playwright automation client."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from fb_bot.config import Settings
from fb_bot.models import IncomingMessage, ListingDraft, PublishResult, ScrapedListing

logger = logging.getLogger(__name__)

FB_HOME_URL = "https://www.facebook.com/"
FB_MARKETPLACE_CREATE_URL = "https://www.facebook.com/marketplace/create/item"
FB_MARKETPLACE_SELLING_URL = "https://www.facebook.com/marketplace/you/selling"
FB_MARKETPLACE_INBOX_URL = "https://www.facebook.com/marketplace/inbox/"
FB_MESSAGES_BASE_URL = "https://www.facebook.com/messages/t/"
MAX_PHOTOS = 10

_THREAD_ID_RE = re.compile(r"/(?:messages/(?:e2ee/)?t|marketplace/(?:inbox|t))/([^/?#]+)")
_ITEM_ID_RE = re.compile(r"/marketplace/item/([^/?#]+)", re.IGNORECASE)
_NUMERIC_ITEM_ID_RE = re.compile(r"/marketplace/item/(\d+)", re.IGNORECASE)
_SOLD_OR_OOS_LINE_RE = re.compile(
    r"^(?:(?:marked\s+as\s+)?sold|out\s+of\s+stock|draft)\b",
    re.IGNORECASE,
)
_SELLING_META_LINE_RE = re.compile(
    r"^(?:active|available|in\s+stock|pending|draft|renew|mark\s+as\s+(?:sold|pending|out\s+of\s+stock|in\s+stock)|"
    r"edit(?:\s+listing)?|share|boost\s+listing|promote(?:\s+(?:now|again|listings?))?|relist(?:\s+this\s+item)?|"
    r"view\s+listing|delete|tip:.*|·?\s*listed\b.*|"
    r"\d+\s+(?:views?|clicks?(?:\s+on\s+listing)?|saves?|chats?|messages?))$",
    re.IGNORECASE,
)
_SELLING_ACTION_ARIA_PREFIX_RE = re.compile(
    r"^(?:mark\s+as\b|share\b|more\s+options\b|promote\b|dismiss\b|edit\b|delete\b|renew\b|boost\b|relist\b|"
    r"the\s+number\s+of\s+times\b|filters\b|list\s+view\b|grid\s+view\b)",
    re.IGNORECASE,
)
_SELLING_STATUS_ARIA_MARKER_RE = re.compile(
    r"(?:,\s*(?:in\s+stock|out\s+of\s+stock|active|available|sold|pending|draft)\b|\blisted\s+on\b)",
    re.IGNORECASE,
)
_SELLING_ARIA_PRICE_SPLIT_RE = re.compile(
    r",\s*(?=(?:AU?D?\s*\$|AUD\s+|\$)\s*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?|free\b)",
    re.IGNORECASE,
)
_TIMESTAMP_LINE_RE = re.compile(
    r"^(?:\d+\s*[smhdwy]|just now|yesterday|mon|tue|wed|thu|fri|sat|sun|\d{1,2}:\d{2}(?:\s*[ap]m)?)$",
    re.IGNORECASE,
)
_INBOX_NOISE_LINE_RE = re.compile(
    r"^(?:[·•\-]|unread(?:\s+message:?)?)$",
    re.IGNORECASE,
)
_INBOX_SYSTEM_PREVIEW_RE = re.compile(
    r"^(?:message\s+not\s+restored|messages\s+and\s+calls\s+are\s+secured\s+with\s+end-to-end\s+encryption|"
    r"to\s+help\s+identify\s+and\s+reduce\s+scams)",
    re.IGNORECASE,
)

_AUTH_URL_MARKERS = (
    "/login",
    "checkpoint",
    "/recover",
    "two_step_verification",
    "auth_platform",
)

_AUTH_MODAL_SELECTORS = (
    '[role="dialog"]:has-text("See more on Facebook")',
    '[role="dialog"]:has-text("Log in to Facebook")',
    '[role="dialog"]:has-text("Log in or sign up")',
    '[role="dialog"] input[type="password"]',
)

_AUTH_INPUT_SELECTORS = (
    'input[name="email"]',
    'input[name="pass"]',
    'form[action*="login"] input[type="password"]',
)

DEFAULT_AUTH_ERROR_MSG = "Facebook session not authenticated. Run './start.sh --login' to log in."


class FacebookAuthError(RuntimeError):
    """Raised when the persisted Facebook session is missing, expired, or requires login."""

_MARKETPLACE_ITEM_URL_RE = re.compile(
    r"^https?://(?:www\.|m\.|mobile\.|web\.)?(?:facebook\.com|fb\.com)/marketplace/item/[^/?#\s]+(?:/[^?#\s]*)?(?:[?#]\S*)?$",
    re.IGNORECASE,
)
_FB_SHARE_URL_RE = re.compile(
    r"^https?://(?:(?:www\.|m\.|mobile\.|web\.)?(?:facebook\.com|fb\.com)/share/[^/?#\s]+|(?:www\.)?fb\.me/[^/?#\s]+)(?:/[^?#\s]*)?(?:[?#]\S*)?$",
    re.IGNORECASE,
)

_PRICE_AUD_RE = re.compile(
    r"(?:AU?D?\s*\$|AUD\s+|\$)\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?",
    re.IGNORECASE,
)
_PRICE_AUD_SUFFIX_RE = re.compile(
    r"\b(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?\s*AUD\b",
    re.IGNORECASE,
)

_UNAVAILABLE_MARKERS = (
    "this listing isn't available",
    "this listing is no longer available",
    "this content isn't available",
    "content isn't available right now",
    "listing is no longer available",
    "item is no longer available",
    "this page isn't available",
)

_CONDITION_LINE_RE = re.compile(
    r"^(?:new|used\s*[-–—]\s*(?:like new|good|fair)|refurbished)$",
    re.IGNORECASE,
)
_LISTED_IN_RE = re.compile(r"\blisted\b.+?\bin\s+(.+)$", re.IGNORECASE)
_AU_LOCATION_RE = re.compile(
    r"^[A-Za-z][A-Za-z\s'\-]+,\s*(?:NSW|VIC|QLD|WA|SA|TAS|ACT|NT)\b",
)
_AU_STATE_POSTCODE_SUFFIX_RE = re.compile(
    r"(?:,?\s*\b(?:NSW|VIC|QLD|WA|SA|TAS|ACT|NT)\b)?(?:\s*\b\d{4}\b)?\s*$",
    re.IGNORECASE,
)


def _extract_suburb_fallback(location: str) -> str | None:
    """Extract a suburb/city query from a full AU street address for FB Location autocomplete."""
    cleaned = (location or "").strip()
    if not cleaned:
        return None
    # If there is a street prefix before a comma (e.g. "123 Example St, Carlton VIC 3053"),
    # take the suburb segment after the comma.
    if "," in cleaned:
        parts = [p.strip() for p in cleaned.split(",") if p.strip()]
        # Pick the first segment after a numeric street address, else the first segment
        candidate = parts[1] if len(parts) >= 2 and re.match(r"^\d", parts[0]) else parts[0]
    else:
        candidate = cleaned
    suburb = _AU_STATE_POSTCODE_SUFFIX_RE.sub("", candidate).strip(" ,")
    if suburb and suburb.lower() != cleaned.lower():
        return suburb
    return None

# Maps generic/legacy category names to Facebook Marketplace AU clickable leaf categories.
_CATEGORY_ALIASES: dict[str, list[str]] = {
    "electronics": ["Electronics & computers", "Mobile phones"],
    "computers": ["Electronics & computers"],
    "phones": ["Mobile phones", "Electronics & computers"],
    "clothing & accessories": [
        "Women's clothing & shoes",
        "Men's clothing & shoes",
        "Bags & luggage",
        "Jewellery and accessories",
    ],
    "clothing": ["Women's clothing & shoes", "Men's clothing & shoes"],
    "accessories": ["Jewellery and accessories", "Bags & luggage"],
    "fashion": ["Women's clothing & shoes", "Men's clothing & shoes", "Bags & luggage"],
    "bags": ["Bags & luggage"],
    "handbags": ["Bags & luggage"],
    "luggage": ["Bags & luggage"],
    "home goods": ["Household", "Furniture", "Garden", "Appliances"],
    "home & garden": ["Household", "Furniture", "Garden", "Tools", "Appliances"],
    "home": ["Household", "Furniture"],
    "sporting goods": ["Sport and outdoors", "Bicycles"],
    "sports": ["Sport and outdoors", "Bicycles"],
    "sports & outdoors": ["Sport and outdoors"],
    "toys & games": ["Toys and games"],
    "toys": ["Toys and games"],
    "entertainment": ["Books, films & music", "Video Games"],
    "books": ["Books, films & music"],
    "music": ["Books, films & music", "Musical Instruments"],
    "health & beauty": ["Health & beauty"],
    "beauty": ["Health & beauty"],
    "baby": ["Baby & children"],
    "baby & kids": ["Baby & children"],
    "kids": ["Baby & children", "Toys and games"],
    "jewelry": ["Jewellery and accessories"],
    "jewellery": ["Jewellery and accessories"],
    "pets": ["Pet supplies"],
    "automotive": ["Car parts"],
    "auto parts": ["Car parts"],
}
_BAG_KEYWORDS_RE = re.compile(
    r"\b(?:bag|tote|backpack|rucksack|luggage|suitcase|handbag|purse|wallet|briefcase|satchel|duffel|duffle|clutch|pouch)\b",
    re.IGNORECASE,
)
_PHONE_KEYWORDS_RE = re.compile(
    r"\b(?:iphone|smartphone|mobile phone|samsung galaxy|pixel \d|phone)\b",
    re.IGNORECASE,
)
_MEN_KEYWORDS_RE = re.compile(r"\b(?:men'?s|mens)\b", re.IGNORECASE)


def _resolve_category_candidates(category: str, title: str = "") -> list[str]:
    """Return ordered Facebook Marketplace AU category labels to try for *category*."""
    raw = (category or "").strip()
    if not raw:
        return []
    key = raw.lower()
    candidates: list[str] = []

    def _add(val: str) -> None:
        if val and val.lower() not in {c.lower() for c in candidates}:
            candidates.append(val)

    # Smart context-aware promotion for broad section-header categories
    if key in ("clothing & accessories", "clothing", "accessories", "fashion"):
        if _BAG_KEYWORDS_RE.search(title):
            _add("Bags & luggage")
        elif _MEN_KEYWORDS_RE.search(title):
            _add("Men's clothing & shoes")
    elif key == "electronics" and _PHONE_KEYWORDS_RE.search(title):
        _add("Mobile phones")

    _add(raw)
    for alias in _CATEGORY_ALIASES.get(key, []):
        _add(alias)
    _add("Miscellaneous")
    return candidates


def is_facebook_share_url(url: str) -> bool:
    """Return True if *url* is a Facebook mobile share or fb.me short URL."""
    if not url or not isinstance(url, str):
        return False
    return bool(_FB_SHARE_URL_RE.match(url.strip()))


def is_marketplace_item_url(url: str) -> bool:
    """Return True if *url* is a valid Facebook Marketplace item URL or Facebook share link."""
    if not url or not isinstance(url, str):
        return False
    cleaned = url.strip()
    return bool(_MARKETPLACE_ITEM_URL_RE.match(cleaned) or _FB_SHARE_URL_RE.match(cleaned))


def _extract_published_listing_url(url: str | None) -> str | None:
    """Extract a canonical ``https://www.facebook.com/marketplace/item/<digits>/`` URL.

    Never returns ``ad_center`` or non-item URLs. If Facebook redirects after publish
    to an ``ad_center`` URL containing ``listing_id``, ``item_id``, or ``target_id``
    query parameters with numeric IDs, normalizes it to the canonical item URL;
    otherwise returns ``None``.
    """
    if not url or not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned:
        return None

    match = _NUMERIC_ITEM_ID_RE.search(cleaned)
    if match:
        return f"https://www.facebook.com/marketplace/item/{match.group(1)}/"

    if "ad_center" in cleaned.lower():
        try:
            params = parse_qs(urlparse(cleaned).query)
        except Exception:
            params = {}
        for key in ("listing_id", "item_id", "target_id"):
            values = params.get(key) or []
            for raw_val in values:
                val = str(raw_val).strip()
                if val.isdigit() and len(val) >= 5:
                    return f"https://www.facebook.com/marketplace/item/{val}/"

    return None


def _normalize_listing_title(title: str) -> str:
    """Normalize a Marketplace listing title for case/whitespace-insensitive matching."""
    return re.sub(r"\s+", " ", (title or "").strip()).lower()


def _extract_listing_urls_from_json(payload: Any, url_map: dict[str, str]) -> None:
    """Recursively extract ``normalized_title -> canonical item URL`` from FB JSON payloads.

    Skips sold (``is_sold: True``) and non-live (``is_live: False``) items and preserves
    the first active match per normalized title so older duplicates cannot overwrite newer
    active listings.
    """
    if isinstance(payload, dict):
        lid = str(payload.get("id") or "").strip()
        raw_title: Any = None
        if "marketplace_listing_title" in payload or "custom_title" in payload:
            raw_title = payload.get("marketplace_listing_title") or payload.get("custom_title")
        elif "title" in payload:
            typename = str(payload.get("__typename") or "")
            if (
                "MarketplaceListing" in typename
                or "CommerceProductItem" in typename
                or any(
                    k in payload
                    for k in ("is_sold", "is_live", "formatted_price", "listing_price", "primary_listing_photo")
                )
            ):
                raw_title = payload.get("title")

        if isinstance(raw_title, dict):
            raw_title = raw_title.get("text")

        if (
            lid.isdigit()
            and len(lid) >= 6
            and isinstance(raw_title, str)
            and raw_title.strip()
            and payload.get("is_sold") is not True
            and payload.get("is_live") is not False
        ):
            norm_title = _normalize_listing_title(raw_title)
            if norm_title:
                url_map.setdefault(norm_title, f"https://www.facebook.com/marketplace/item/{lid}/")

        for value in payload.values():
            if isinstance(value, (dict, list)):
                _extract_listing_urls_from_json(value, url_map)
    elif isinstance(payload, list):
        for item in payload:
            if isinstance(item, (dict, list)):
                _extract_listing_urls_from_json(item, url_map)


def _extract_listing_urls_from_text(text: str, url_map: dict[str, str]) -> None:
    """Parse JSON or newline-delimited FB GraphQL text and populate *url_map*."""
    if not text or not isinstance(text, str):
        return
    if not any(
        marker in text
        for marker in ("marketplace_listing_title", "MarketplaceListing", "GroupCommerceProductItem", "custom_title")
    ):
        return

    for line in text.splitlines():
        chunk = line.strip()
        if not chunk:
            continue
        if chunk.startswith("for (;;);"):
            chunk = chunk[9:].lstrip()
        try:
            data = json.loads(chunk)
        except (ValueError, TypeError):
            continue
        _extract_listing_urls_from_json(data, url_map)


def _parse_price_aud(price_text: str) -> int | None:
    """Parse an Australian dollar price string (e.g. '$120', 'A$1,250', 'AU$85', 'Free') into an integer."""
    if not price_text or not isinstance(price_text, str):
        return None
    cleaned = price_text.strip()
    if not cleaned:
        return None

    for pattern in (_PRICE_AUD_RE, _PRICE_AUD_SUFFIX_RE):
        match = pattern.search(cleaned)
        if match:
            whole = match.group(1).replace(",", "")
            cents = match.group(2)
            value = float(f"{whole}.{cents}") if cents is not None else float(whole)
            return int(round(value))

    if re.search(r"\bfree\b", cleaned, re.IGNORECASE):
        return 0

    return None


_LISTED_ON_DMY_RE = re.compile(
    r"\blisted\s+on\s+(\d{1,2})/(\d{1,2})/(\d{2,4})\b",
    re.IGNORECASE,
)
_LISTED_ON_DM_RE = re.compile(
    r"\blisted\s+on\s+(\d{1,2})/(\d{1,2})(?!\s*/\d)\b",
    re.IGNORECASE,
)
_LISTED_RELATIVE_RE = re.compile(
    r"\blisted\s+(?:over\s+)?(?:(an?|a\s+few|\d+)\s+)?"
    r"(seconds?|minutes?|hours?|days?|weeks?|months?|years?)\s+ago\b",
    re.IGNORECASE,
)
_LISTED_TODAY_RE = re.compile(
    r"\blisted\s+(?:today|just\s+now|a\s+moment\s+ago)\b",
    re.IGNORECASE,
)
_LISTED_YESTERDAY_RE = re.compile(r"\blisted\s+yesterday\b", re.IGNORECASE)


def _parse_listed_at(text: str, now: datetime | None = None) -> str | None:
    """Parse a Facebook Marketplace 'Listed ...' date substring into an ISO-8601 UTC timestamp.

    Supports AU DD/MM and DD/MM/YYYY (or DD/MM/YY) dates as well as relative strings
    such as 'Listed today', 'Listed yesterday', 'Listed 3 days ago', 'Listed a week ago',
    'Listed 2 months ago', etc. Returns None if no recognizable listed date is found.
    """
    if not text or not isinstance(text, str):
        return None

    if now is None:
        ref = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        ref = now.replace(tzinfo=timezone.utc)
    else:
        ref = now.astimezone(timezone.utc)
    ref = ref.replace(microsecond=0)

    # 1. Explicit DD/MM/YYYY or DD/MM/YY (AU day/month/year)
    match_dmy = _LISTED_ON_DMY_RE.search(text)
    if match_dmy:
        day = int(match_dmy.group(1))
        month = int(match_dmy.group(2))
        year = int(match_dmy.group(3))
        if year < 100:
            year += 2000
        try:
            dt = datetime(year, month, day, 0, 0, 0, tzinfo=timezone.utc)
            return dt.isoformat()
        except ValueError:
            return None

    # 2. AU DD/MM without year (roll back to previous year if in the future relative to ref)
    match_dm = _LISTED_ON_DM_RE.search(text)
    if match_dm:
        day = int(match_dm.group(1))
        month = int(match_dm.group(2))
        year = ref.year
        try:
            dt = datetime(year, month, day, 0, 0, 0, tzinfo=timezone.utc)
            if dt.date() > ref.date():
                dt = datetime(year - 1, month, day, 0, 0, 0, tzinfo=timezone.utc)
            return dt.isoformat()
        except ValueError:
            # Handle Feb 29 when ref.year is not a leap year (roll back to previous year)
            if day == 29 and month == 2:
                try:
                    dt = datetime(year - 1, month, day, 0, 0, 0, tzinfo=timezone.utc)
                    return dt.isoformat()
                except ValueError:
                    return None
            return None

    # 3. 'Listed today' / 'Listed just now' / 'Listed a moment ago'
    if _LISTED_TODAY_RE.search(text):
        return ref.isoformat()

    # 4. 'Listed yesterday'
    if _LISTED_YESTERDAY_RE.search(text):
        return (ref - timedelta(days=1)).isoformat()

    # 5. Relative 'Listed [a|an|a few|N] <unit> ago'
    match_rel = _LISTED_RELATIVE_RE.search(text)
    if match_rel:
        qty_raw = (match_rel.group(1) or "1").strip().lower()
        unit = match_rel.group(2).strip().lower().rstrip("s")
        if qty_raw in ("a", "an"):
            qty = 1
        elif qty_raw == "a few":
            qty = 0 if unit == "second" else 2
        else:
            try:
                qty = int(qty_raw)
            except ValueError:
                return None

        if unit == "second":
            delta = timedelta(seconds=qty)
        elif unit == "minute":
            delta = timedelta(minutes=qty)
        elif unit == "hour":
            delta = timedelta(hours=qty)
        elif unit == "day":
            delta = timedelta(days=qty)
        elif unit == "week":
            delta = timedelta(weeks=qty)
        elif unit == "month":
            delta = timedelta(days=qty * 30)
        elif unit == "year":
            delta = timedelta(days=qty * 365)
        else:
            return None
        return (ref - delta).isoformat()

    return None


def _default_playwright_factory() -> Any:
    from playwright.async_api import async_playwright

    return async_playwright()


class FBMarketplaceClient:
    """Async Playwright client for Facebook Marketplace using a persistent Chromium profile.

    All browser operations are serialized via ``self._lock`` so publishing and
    future Messenger polling never contend for the same persistent profile.
    """

    def __init__(
        self,
        settings: Settings,
        playwright_factory: Callable[[], Any] | None = None,
        action_delay: tuple[float, float] = (0.25, 0.7),
    ) -> None:
        self.settings = settings
        self._lock = asyncio.Lock()
        self._playwright_factory = playwright_factory or _default_playwright_factory
        self._action_delay = action_delay
        self._playwright: Any | None = None
        self._context: Any | None = None
        self._context_headless: bool | None = None

    @property
    def lock(self) -> asyncio.Lock:
        """Shared lock serializing all browser/profile operations."""
        return self._lock

    @property
    def storage_state_path(self) -> Path:
        """Path to the backed-up Playwright storage state (cookies) file."""
        return Path(self.settings.data_dir) / "fb_storage_state.json"

    def _ensure_dirs(self) -> None:
        Path(self.settings.fb_profile_dir).mkdir(parents=True, exist_ok=True)
        Path(self.settings.screenshots_dir).mkdir(parents=True, exist_ok=True)

    async def _human_delay(self) -> None:
        low, high = self._action_delay
        if high <= 0:
            return
        await asyncio.sleep(random.uniform(low, high))

    async def _close_unlocked(self) -> None:
        if self._context is not None:
            try:
                await self._context.close()
            except Exception as exc:  # pragma: no cover - defensive cleanup
                logger.debug("Error closing browser context: %s", exc)
            finally:
                self._context = None
                self._context_headless = None

        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception as exc:  # pragma: no cover - defensive cleanup
                logger.debug("Error stopping playwright: %s", exc)
            finally:
                self._playwright = None

    async def _ensure_context(self, headless: bool) -> Any:
        self._ensure_dirs()
        if self._context is not None and self._context_headless == headless:
            return self._context

        if self._context is not None:
            await self._close_unlocked()

        if self._playwright is None:
            self._playwright = await self._playwright_factory().start()

        self._context = await self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(self.settings.fb_profile_dir),
            headless=headless,
            channel="chromium",
            viewport={"width": 1280, "height": 900},
            locale="en-AU",
            timezone_id="Australia/Melbourne",
            args=["--disable-blink-features=AutomationControlled"],
        )
        self._context_headless = headless

        if not await self._has_auth_cookies(self._context) and self.storage_state_path.exists():
            await self._restore_cookies_from_storage_state(self._context)

        return self._context

    async def _save_storage_state(self, context: Any) -> None:
        """Persist browser cookies to a 0600 JSON backup file if supported by the context."""
        storage_state_fn = getattr(context, "storage_state", None)
        if not callable(storage_state_fn):
            return
        try:
            self.storage_state_path.parent.mkdir(parents=True, exist_ok=True)
            await storage_state_fn(path=str(self.storage_state_path))
            if self.storage_state_path.exists():
                os.chmod(self.storage_state_path, 0o600)
        except Exception as exc:
            logger.warning("Failed to save Facebook storage state backup: %s", exc)

    async def _restore_cookies_from_storage_state(self, context: Any) -> bool:
        """Restore cookies from the JSON storage state backup into the browser context."""
        add_cookies_fn = getattr(context, "add_cookies", None)
        if not callable(add_cookies_fn):
            return False
        try:
            raw = json.loads(self.storage_state_path.read_text(encoding="utf-8"))
            cookies = raw.get("cookies") if isinstance(raw, dict) else None
            if not isinstance(cookies, list) or not cookies:
                return False
            await add_cookies_fn(cookies)
            logger.info(
                "Restored %d Facebook cookies from storage state backup %s",
                len(cookies),
                self.storage_state_path,
            )
            return True
        except Exception as exc:
            logger.warning("Failed to restore Facebook cookies from %s: %s", self.storage_state_path, exc)
            return False

    async def _has_auth_cookies(self, context: Any, *, require_xs: bool = False) -> bool:
        """Return True if Facebook session cookies exist in the browser context."""
        try:
            cookies = await context.cookies(FB_HOME_URL)
        except Exception as exc:
            logger.debug("Failed to inspect Facebook cookies: %s", exc)
            return False

        cookie_map = {
            str(c.get("name") or ""): str(c.get("value") or "").strip()
            for c in cookies
            if isinstance(c, dict)
        }
        if not cookie_map.get("c_user"):
            return False
        if require_xs and not cookie_map.get("xs"):
            return False
        return True

    async def _get_page(self, context: Any) -> Any:
        pages = getattr(context, "pages", None)
        if pages:
            return pages[0]
        return await context.new_page()

    async def _is_logged_out_or_checkpoint(self, page: Any) -> tuple[bool, str | None]:
        url = (getattr(page, "url", "") or "").lower()
        for marker in _AUTH_URL_MARKERS:
            if marker in url:
                if "checkpoint" in marker or "two_step" in marker:
                    return True, f"Facebook security checkpoint required ({page.url}). Run './start.sh --login' to re-authenticate."
                return True, f"Facebook session expired or logged out ({page.url}). Run './start.sh --login' to log in again."

        for selector in _AUTH_INPUT_SELECTORS:
            try:
                locator = page.locator(selector).first
                if await locator.is_visible(timeout=1000):
                    return True, "Facebook login form detected. Run './start.sh --login' to authenticate."
            except Exception:
                continue

        for selector in _AUTH_MODAL_SELECTORS:
            try:
                locator = page.locator(selector).first
                if await locator.is_visible(timeout=500):
                    return True, "Facebook login modal detected. Run './start.sh --login' to authenticate."
            except Exception:
                continue

        return False, None

    async def _capture_screenshot(self, page: Any, prefix: str = "fb_error") -> str | None:
        try:
            self._ensure_dirs()
            ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
            path = Path(self.settings.screenshots_dir) / f"{prefix}_{ts}.png"
            await page.screenshot(path=str(path), full_page=True)
            return str(path)
        except Exception as exc:
            logger.warning("Failed to capture screenshot: %s", exc)
            return None

    async def _scroll_into_view(self, locator: Any) -> None:
        scroll_fn = getattr(locator, "scroll_into_view_if_needed", None)
        if callable(scroll_fn):
            try:
                await scroll_fn(timeout=2000)
            except Exception:
                pass

    async def _scroll_create_sidebar(self, page: Any, position: str = "bottom") -> None:
        """Scroll the independent left form sidebar on /marketplace/create/item."""
        evaluate_fn = getattr(page, "evaluate", None)
        if not callable(evaluate_fn):
            return
        try:
            await evaluate_fn(
                """(pos) => {
                    document.querySelectorAll('div').forEach((el) => {
                        const st = getComputedStyle(el);
                        const r = el.getBoundingClientRect();
                        if ((st.overflowY === 'auto' || st.overflowY === 'scroll')
                            && el.scrollHeight > el.clientHeight + 20
                            && r.x < 500 && r.width > 200 && r.width < 600) {
                            if (pos === 'bottom') {
                                el.scrollTop = el.scrollHeight;
                            } else if (pos === 'middle') {
                                el.scrollTop = Math.floor(el.scrollHeight / 2);
                            } else {
                                el.scrollTop = 0;
                            }
                        }
                    });
                }""",
                position,
            )
        except Exception:
            pass

    async def _expand_more_details(self, page: Any) -> bool:
        """Expand the collapsible 'More details' section on Facebook Marketplace create form."""
        candidates = [
            lambda: page.locator('[role="button"]:has-text("More details")').first,
            lambda: page.locator('div[role="button"]:has-text("Attract more interest")').first,
        ]
        more_btn = await self._first_visible_locator(page, candidates, timeout_ms=2000)
        if more_btn is None:
            # Scroll sidebar down in case 'More details' is below the fold
            await self._scroll_create_sidebar(page, "bottom")
            more_btn = await self._first_visible_locator(page, candidates, timeout_ms=1500)
        if more_btn is None:
            return False

        try:
            get_attr = getattr(more_btn, "get_attribute", None)
            expanded = await get_attr("aria-expanded") if callable(get_attr) else None
            if expanded == "true":
                return True
        except Exception:
            pass

        await self._scroll_into_view(more_btn)
        await more_btn.click()
        await self._human_delay()
        return True

    async def _first_visible_locator(self, page: Any, candidates: list[Callable[[], Any]], timeout_ms: int = 3000) -> Any | None:
        for make_locator in candidates:
            try:
                locator = make_locator()
                if await locator.is_visible(timeout=timeout_ms):
                    return locator
            except Exception:
                continue
        return None

    async def _fill_text_field(
        self,
        page: Any,
        field_name: str,
        value: str,
        candidates: list[Callable[[], Any]],
    ) -> None:
        locator = await self._first_visible_locator(page, candidates)
        if locator is None:
            raise RuntimeError(f"Could not locate Facebook Marketplace '{field_name}' input field.")
        await self._scroll_into_view(locator)
        await locator.click()
        await self._human_delay()
        await locator.fill(value)
        await self._human_delay()

    async def _select_dropdown(
        self,
        page: Any,
        field_name: str,
        value: str,
        trigger_candidates: list[Callable[[], Any]],
        required: bool = True,
        fallback_values: list[str] | None = None,
    ) -> bool:
        trigger = await self._first_visible_locator(page, trigger_candidates)
        if trigger is None:
            if required:
                raise RuntimeError(f"Could not locate Facebook Marketplace '{field_name}' dropdown.")
            return False

        await self._scroll_into_view(trigger)
        await trigger.click()
        await self._human_delay()

        values_to_try: list[str] = []
        for raw_val in [value, *(fallback_values or [])]:
            cleaned = (raw_val or "").strip()
            if cleaned and cleaned.lower() not in {v.lower() for v in values_to_try}:
                values_to_try.append(cleaned)

        # Detect whether this dropdown rendered a dialog with button items (e.g. FB AU Category)
        has_dialog_buttons = False
        try:
            dlg_btns = page.locator('[role="dialog"] [role="button"]')
            if await dlg_btns.count() > 0:
                has_dialog_buttons = True
        except Exception:
            has_dialog_buttons = False

        for candidate_value in values_to_try:
            # Normalize hyphens/en-dashes so "Used - Good" matches "Used – Good"
            pattern = re.escape(candidate_value).replace(r"\-", r"[-–—]")
            option_regex = re.compile(rf"^{pattern}$", re.IGNORECASE)
            # Dialog buttons often append "\nDelivery available" after the label
            prefix_regex = re.compile(rf"^{pattern}(?:\s|$)", re.IGNORECASE)
            partial_regex = re.compile(pattern, re.IGNORECASE)

            option_candidates: list[Callable[[], Any]] = [
                lambda r=option_regex: page.get_by_role("option", name=r).first,
                lambda r=option_regex: page.get_by_role("menuitem", name=r).first,
                lambda r=option_regex: page.get_by_role("menuitemradio", name=r).first,
                lambda r=partial_regex: page.get_by_role("option", name=r).first,
                lambda r=partial_regex: page.get_by_role("menuitem", name=r).first,
            ]
            if has_dialog_buttons:
                option_candidates.extend(
                    [
                        lambda r=prefix_regex: page.locator('[role="dialog"] [role="button"]').filter(has_text=r).first,
                        lambda r=partial_regex: page.locator('[role="dialog"] [role="button"]').filter(has_text=r).first,
                    ]
                )
            else:
                option_candidates.extend(
                    [
                        lambda r=option_regex: page.get_by_text(r).first,
                        lambda r=partial_regex: page.get_by_text(r).first,
                    ]
                )

            option = await self._first_visible_locator(page, option_candidates, timeout_ms=1500)
            if option is not None:
                await self._scroll_into_view(option)
                await option.click()
                await self._human_delay()
                return True

        # Fallback: if dropdown supports typing/filtering, try typing and picking the first option
        if not has_dialog_buttons:
            try:
                await page.keyboard.type(value.strip())
                await self._human_delay()
                fallback_opt = await self._first_visible_locator(
                    page,
                    [
                        lambda: page.get_by_role("option").first,
                        lambda: page.get_by_role("menuitem").first,
                    ],
                    timeout_ms=1500,
                )
                if fallback_opt is not None:
                    await self._scroll_into_view(fallback_opt)
                    await fallback_opt.click()
                    await self._human_delay()
                    return True
            except Exception:
                pass

        # Close any open dropdown popup cleanly so it doesn't obscure subsequent fields
        try:
            keyboard = getattr(page, "keyboard", None)
            if keyboard is not None and callable(getattr(keyboard, "press", None)):
                await keyboard.press("Escape")
        except Exception:
            pass

        if required:
            raise RuntimeError(f"Could not select option '{value}' in '{field_name}' dropdown.")
        logger.warning("Could not match '%s' in '%s' dropdown; continuing.", value, field_name)
        return False

    async def _upload_photos(self, page: Any, photo_paths: list[str]) -> None:
        if not photo_paths:
            return
        files = [str(p) for p in photo_paths[:MAX_PHOTOS]]
        selectors = (
            'input[type="file"][accept*="image"]',
            'input[type="file"]',
        )
        for selector in selectors:
            try:
                file_input = page.locator(selector).first
                if await file_input.count() > 0:
                    await file_input.set_input_files(files)
                    await self._human_delay()
                    return
            except Exception:
                continue
        raise RuntimeError("Could not locate Facebook Marketplace photo upload input.")

    async def _wait_for_visible(self, locator: Any, timeout_ms: int = 3000) -> bool:
        """Wait up to *timeout_ms* for *locator* to become visible.

        Playwright's ``locator.is_visible()`` returns immediately without waiting,
        so async-loaded UI elements (such as Location autocomplete suggestions)
        must use ``locator.wait_for(state="visible", timeout=...)`` when available.
        """
        wait_for_fn = getattr(locator, "wait_for", None)
        if callable(wait_for_fn):
            try:
                await wait_for_fn(state="visible", timeout=timeout_ms)
                return True
            except Exception:
                return False
        try:
            return bool(await locator.is_visible(timeout=timeout_ms))
        except Exception:
            return False

    async def _wait_for_hidden(self, locator: Any, timeout_ms: int = 1500) -> bool:
        """Wait up to *timeout_ms* for *locator* to become hidden/detached."""
        wait_for_fn = getattr(locator, "wait_for", None)
        if callable(wait_for_fn):
            try:
                await wait_for_fn(state="hidden", timeout=timeout_ms)
                return True
            except Exception:
                return False
        try:
            return not bool(await locator.is_visible(timeout=timeout_ms))
        except Exception:
            return True

    async def _find_location_suggestion(self, page: Any, timeout_ms: int = 4000) -> Any | None:
        """Wait for a Facebook Location autocomplete suggestion to appear and return it."""
        combined = page.locator(
            'ul[role="listbox"] li[role="option"], [role="listbox"] [role="option"], ul[role="listbox"] li'
        ).first
        if await self._wait_for_visible(combined, timeout_ms=timeout_ms):
            return combined

        fallback_candidates = [
            lambda: page.get_by_role("option").first,
            lambda: page.locator('ul[role="listbox"] li').first,
            lambda: page.locator('[role="listbox"] [role="option"]').first,
        ]
        for make_locator in fallback_candidates:
            try:
                cand = make_locator()
                if await self._wait_for_visible(cand, timeout_ms=500):
                    return cand
            except Exception:
                continue
        return None

    async def _is_listbox_open(self, page: Any) -> bool:
        """Return True if a Location autocomplete listbox is currently visible."""
        try:
            listbox = page.locator('ul[role="listbox"], [role="listbox"]').first
            return bool(await listbox.is_visible(timeout=300))
        except Exception:
            return False

    async def _commit_location_suggestion(self, page: Any, input_locator: Any, suggestion: Any) -> bool:
        """Click an autocomplete suggestion and verify the dropdown closes, with keyboard fallback."""
        listbox = page.locator('ul[role="listbox"], [role="listbox"]').first
        try:
            await self._scroll_into_view(suggestion)
            await suggestion.click()
            await self._human_delay()
            if await self._wait_for_hidden(listbox, timeout_ms=1500):
                return True
        except Exception as exc:
            logger.debug("Direct click on location suggestion failed, trying keyboard fallback: %s", exc)

        # Keyboard fallback: ArrowDown + Enter on the Location input
        keyboard = getattr(page, "keyboard", None)
        if keyboard is not None and callable(getattr(keyboard, "press", None)):
            try:
                await input_locator.click()
                await keyboard.press("ArrowDown")
                await asyncio.sleep(0.15)
                await keyboard.press("Enter")
                await self._human_delay()
                if await self._wait_for_hidden(listbox, timeout_ms=1500):
                    return True
            except Exception as exc:
                logger.debug("Keyboard fallback for location suggestion failed: %s", exc)

        return not await self._is_listbox_open(page)

    async def _fill_location(self, page: Any, location: str) -> None:
        if not location.strip():
            return
        candidates = [
            lambda: page.locator('input[aria-label="Location"]').first,
            lambda: page.get_by_label(re.compile(r"location", re.IGNORECASE)).first,
            lambda: page.get_by_role("combobox", name=re.compile(r"location", re.IGNORECASE)).first,
            lambda: page.locator('input[placeholder*="Location" i]').first,
            lambda: page.locator('label:has-text("Location") input').first,
        ]
        locator = await self._first_visible_locator(page, candidates, timeout_ms=2500)
        if locator is None:
            await self._scroll_create_sidebar(page, "bottom")
            locator = await self._first_visible_locator(page, candidates, timeout_ms=2000)
        if locator is None:
            logger.warning("Location input not found; using Facebook default location.")
            return

        await self._scroll_into_view(locator)
        await locator.click()
        await self._human_delay()
        await locator.fill(location.strip())
        await self._human_delay()

        suburb_fallback = _extract_suburb_fallback(location)
        # Wait shorter on a full street address when we have a suburb fallback ready
        first_wait_ms = 2000 if suburb_fallback else 4500
        suggestion = await self._find_location_suggestion(page, timeout_ms=first_wait_ms)

        if suggestion is None and suburb_fallback:
            await locator.fill(suburb_fallback)
            await self._human_delay()
            suggestion = await self._find_location_suggestion(page, timeout_ms=4500)

        if suggestion is not None:
            committed = await self._commit_location_suggestion(page, locator, suggestion)
            if not committed:
                logger.warning("Location autocomplete dropdown remained open after selection attempt.")
        else:
            # No suggestion rendered; try keyboard ArrowDown+Enter as last resort if a listbox appeared late
            if await self._is_listbox_open(page):
                keyboard = getattr(page, "keyboard", None)
                if keyboard is not None and callable(getattr(keyboard, "press", None)):
                    try:
                        await keyboard.press("ArrowDown")
                        await asyncio.sleep(0.15)
                        await keyboard.press("Enter")
                        await self._human_delay()
                    except Exception:
                        pass
            else:
                logger.warning("No Facebook Location autocomplete suggestions appeared for '%s'.", location)

    async def _diagnose_incomplete_fields(self, page: Any) -> list[str]:
        """Inspect Marketplace Step-1 form fields to explain why Next/Publish is disabled."""
        issues: list[str] = []
        if await self._is_listbox_open(page):
            issues.append("Location autocomplete dropdown is still open/unselected")

        evaluate_fn = getattr(page, "evaluate", None)
        if not callable(evaluate_fn):
            return issues

        try:
            field_issues = await evaluate_fn(
                """() => {
                    const problems = [];
                    const seen = new Set();
                    for (const el of document.querySelectorAll('input, textarea, [role="combobox"]')) {
                        const r = el.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        const label = (
                            el.getAttribute('aria-label')
                            || (el.closest('label') ? el.closest('label').innerText.split('\\n')[0] : '')
                            || el.getAttribute('placeholder')
                            || ''
                        ).trim();
                        if (!label || seen.has(label.toLowerCase())) continue;
                        seen.add(label.toLowerCase());
                        const isInvalid = el.getAttribute('aria-invalid') === 'true';
                        const val = el.value !== undefined ? String(el.value).trim() : (el.innerText || '').trim();
                        if (isInvalid) {
                            problems.push(`${label} (invalid)`);
                        } else if (/^(title|price|category|condition|location)$/i.test(label) && !val) {
                            problems.push(`${label} (empty)`);
                        }
                    }
                    return problems;
                }"""
            )
            if isinstance(field_issues, list):
                issues.extend(str(item) for item in field_issues if item)
        except Exception:
            pass
        return issues

    async def _is_button_disabled(self, btn: Any) -> bool:
        """Return True if *btn* has ``aria-disabled='true'`` or HTML ``disabled``."""
        get_attr = getattr(btn, "get_attribute", None)
        if not callable(get_attr):
            return False
        try:
            aria_disabled = await get_attr("aria-disabled")
            if isinstance(aria_disabled, str) and aria_disabled.lower() == "true":
                return True
            disabled_attr = await get_attr("disabled")
            if disabled_attr is not None:
                return True
        except Exception:
            return False
        return False

    async def _click_action_button(self, page: Any, label: str, required: bool = True) -> bool:
        pattern = re.compile(rf"^{re.escape(label)}$", re.IGNORECASE)
        candidates = [
            lambda: page.get_by_role("button", name=pattern).first,
            lambda: page.locator(f'div[role="button"][aria-label="{label}"]').first,
            lambda: page.locator(f'[aria-label="{label}"]').first,
            lambda: page.locator(f'div[role="button"]:has-text("{label}")').first,
        ]
        btn = await self._first_visible_locator(page, candidates, timeout_ms=1000)
        if btn is None:
            # Wait for async step transitions (e.g. Step 1 Next -> Step 2 Publish)
            primary = page.locator(f'div[role="button"][aria-label="{label}"]').first
            if await self._wait_for_visible(primary, timeout_ms=5000 if required else 2000):
                btn = primary
            else:
                btn = await self._first_visible_locator(page, candidates, timeout_ms=1000)
        if btn is None:
            if required:
                raise RuntimeError(f"Could not locate Facebook Marketplace '{label}' button.")
            return False

        # Give React a short window to enable the button after form mutations (e.g. Location commit)
        disabled = await self._is_button_disabled(btn)
        if disabled:
            for _ in range(10):
                await asyncio.sleep(0.2)
                disabled = await self._is_button_disabled(btn)
                if not disabled:
                    break
        if disabled:
            issues = await self._diagnose_incomplete_fields(page)
            detail = f" Unset/invalid fields: {', '.join(issues)}." if issues else ""
            msg = f"Facebook Marketplace '{label}' button remained disabled (aria-disabled='true').{detail}"
            logger.error(msg)
            raise RuntimeError(msg)

        await self._scroll_into_view(btn)
        await btn.click()
        await self._human_delay()
        return True

    async def login_interactive(self, timeout_sec: int = 300, poll_interval_sec: float = 2.0) -> bool:
        """Open a visible Chromium window to Facebook so the user can log in and pass 2FA."""
        async with self._lock:
            logged_in = False
            try:
                context = await self._ensure_context(headless=False)
                page = await self._get_page(context)
                await page.goto(FB_HOME_URL, wait_until="domcontentloaded", timeout=30000)

                print(
                    "\n[FB Login] A Chromium window has opened to Facebook.\n"
                    "Please log in and complete any 2FA / security prompts in that browser.\n"
                    f"Waiting up to {timeout_sec}s for login to complete...\n",
                    flush=True,
                )

                deadline = asyncio.get_running_loop().time() + timeout_sec
                while asyncio.get_running_loop().time() < deadline:
                    has_session_cookies = await self._has_auth_cookies(context, require_xs=True)
                    logged_out, _ = await self._is_logged_out_or_checkpoint(page)
                    if has_session_cookies and not logged_out:
                        logged_in = True
                        break
                    await asyncio.sleep(poll_interval_sec)

                if logged_in:
                    # Verify Marketplace create page is accessible without a login modal
                    try:
                        await page.goto(FB_MARKETPLACE_CREATE_URL, wait_until="domcontentloaded", timeout=30000)
                        await self._human_delay()
                        has_session_cookies = await self._has_auth_cookies(context, require_xs=True)
                        logged_out, reason = await self._is_logged_out_or_checkpoint(page)
                        if not has_session_cookies or logged_out:
                            logger.warning("Post-login Marketplace verification failed: %s", reason or "missing session cookies")
                            logged_in = False
                        else:
                            await self._save_storage_state(context)
                    except Exception as exc:
                        logger.warning("Post-login Marketplace check failed: %s", exc)
                        logged_in = False
            finally:
                # Always flush and close persistent profile cleanly so cookies persist to disk
                await self._close_unlocked()

            return logged_in

    async def check_session(self) -> bool:
        """Check headlessly whether the persisted Facebook session is still authenticated."""
        async with self._lock:
            try:
                context = await self._ensure_context(headless=self.settings.fb_headless)
                if not await self._has_auth_cookies(context):
                    logger.info("Facebook session check failed: missing c_user cookie.")
                    return False
                page = await self._get_page(context)
                await page.goto(FB_MARKETPLACE_CREATE_URL, wait_until="domcontentloaded", timeout=30000)
                await self._human_delay()
                if not await self._has_auth_cookies(context):
                    logger.info("Facebook session check failed: c_user cookie missing after navigation.")
                    return False
                logged_out, reason = await self._is_logged_out_or_checkpoint(page)
                if logged_out:
                    logger.info("Facebook session check failed: %s", reason)
                    return False
                return True
            except Exception as exc:
                logger.warning("Facebook session check error: %s", exc)
                return False

    async def publish_listing(self, draft: ListingDraft) -> PublishResult:
        """Publish a ListingDraft to Facebook Marketplace."""
        async with self._lock:
            page: Any | None = None
            try:
                context = await self._ensure_context(headless=self.settings.fb_headless)
                page = await self._get_page(context)

                await page.goto(FB_MARKETPLACE_CREATE_URL, wait_until="domcontentloaded", timeout=30000)
                await self._human_delay()

                logged_out, reason = await self._is_logged_out_or_checkpoint(page)
                if not logged_out and not await self._has_auth_cookies(context):
                    logged_out = True
                    reason = DEFAULT_AUTH_ERROR_MSG
                if logged_out:
                    screenshot = await self._capture_screenshot(page, prefix="fb_auth")
                    return PublishResult(
                        success=False,
                        error=reason or DEFAULT_AUTH_ERROR_MSG,
                        screenshot_path=screenshot,
                    )

                # 1. Photos
                await self._upload_photos(page, draft.photo_paths)

                # 2. Title
                await self._fill_text_field(
                    page,
                    "Title",
                    draft.title,
                    [
                        lambda: page.get_by_label(re.compile(r"^title$", re.IGNORECASE)).first,
                        lambda: page.get_by_role("textbox", name=re.compile(r"title", re.IGNORECASE)).first,
                        lambda: page.locator('input[placeholder*="Title" i]').first,
                        lambda: page.locator('label:has-text("Title") input').first,
                    ],
                )

                # 3. Price
                await self._fill_text_field(
                    page,
                    "Price",
                    str(draft.price),
                    [
                        lambda: page.get_by_label(re.compile(r"^price$", re.IGNORECASE)).first,
                        lambda: page.get_by_role("textbox", name=re.compile(r"price", re.IGNORECASE)).first,
                        lambda: page.locator('input[placeholder*="Price" i]').first,
                        lambda: page.locator('label:has-text("Price") input').first,
                    ],
                )

                # 4. Category
                if draft.category:
                    category_candidates = _resolve_category_candidates(draft.category, draft.title)
                    await self._select_dropdown(
                        page,
                        "Category",
                        category_candidates[0],
                        [
                            lambda: page.locator('label[role="combobox"]:has-text("Category")').first,
                            lambda: page.get_by_label(re.compile(r"category", re.IGNORECASE)).first,
                            lambda: page.get_by_role("combobox", name=re.compile(r"category", re.IGNORECASE)).first,
                            lambda: page.locator('[aria-label*="Category" i]').first,
                            lambda: page.locator('label:has-text("Category")').first,
                        ],
                        required=False,
                        fallback_values=category_candidates[1:],
                    )

                # 5. Condition
                if draft.condition:
                    await self._select_dropdown(
                        page,
                        "Condition",
                        draft.condition,
                        [
                            lambda: page.locator('label[role="combobox"]:has-text("Condition")').first,
                            lambda: page.get_by_label(re.compile(r"condition", re.IGNORECASE)).first,
                            lambda: page.get_by_role("combobox", name=re.compile(r"condition", re.IGNORECASE)).first,
                            lambda: page.locator('[aria-label*="Condition" i]').first,
                            lambda: page.locator('label:has-text("Condition")').first,
                        ],
                        required=False,
                    )

                # 6. Expand "More details" if collapsed (hides Description & Location on FB AU)
                await self._expand_more_details(page)

                # 7. Description
                if draft.description:
                    await self._fill_text_field(
                        page,
                        "Description",
                        draft.description,
                        [
                            lambda: page.locator('label:has-text("Description") textarea').first,
                            lambda: page.get_by_label(re.compile(r"description", re.IGNORECASE)).first,
                            lambda: page.get_by_role("textbox", name=re.compile(r"description", re.IGNORECASE)).first,
                            lambda: page.locator('textarea[placeholder*="Description" i]').first,
                            lambda: page.locator('textarea[aria-label*="Description" i]').first,
                        ],
                    )

                # 8. Location
                await self._fill_location(page, draft.location)

                # 8. Next -> Publish
                await self._click_action_button(page, "Next", required=False)
                await self._click_action_button(page, "Publish", required=True)

                # 9. Wait for redirect / confirmation
                listing_url = await self._wait_for_publish_confirmation(page)
                return PublishResult(success=True, listing_url=listing_url)

            except Exception as exc:
                logger.exception("Failed to publish listing to Facebook Marketplace")
                screenshot = await self._capture_screenshot(page, prefix="fb_publish_error") if page is not None else None
                return PublishResult(
                    success=False,
                    error=str(exc),
                    screenshot_path=screenshot,
                )

    async def _wait_for_publish_confirmation(self, page: Any) -> str | None:
        try:
            await page.wait_for_url(
                re.compile(r"facebook\.com/(?:marketplace/(?:item/|you/selling)|ad_center/)"),
                timeout=15000,
            )
        except Exception:
            await self._human_delay()

        url = getattr(page, "url", None)
        return _extract_published_listing_url(url)

    @staticmethod
    def _parse_thread_preview(thread_id: str, raw_text: str) -> IncomingMessage | None:
        """Parse a Messenger/Marketplace thread row's text into an IncomingMessage."""
        lines = [
            line.strip()
            for line in raw_text.splitlines()
            if line.strip() and not _INBOX_NOISE_LINE_RE.match(line.strip())
        ]
        # Drop trailing relative timestamp lines like "2m", "4h", "1d", "Yesterday"
        while len(lines) > 1 and _TIMESTAMP_LINE_RE.match(lines[-1]):
            lines.pop()

        if len(lines) < 2:
            return None

        message_text = lines[-1]
        # Skip threads where the latest visible message is outbound ("You: ...")
        if re.match(r"^you(?::|\s+sent\b)", message_text, re.IGNORECASE):
            return None
        # Skip non-buyer system notices / unrestored E2EE placeholders
        if _INBOX_SYSTEM_PREVIEW_RE.match(message_text):
            return None

        header = lines[0]
        buyer_name = header
        listing_title = ""

        # Common Marketplace format: "Buyer Name · Listing Title"
        if "·" in header:
            parts = [p.strip() for p in header.split("·", 1)]
            buyer_name, listing_title = parts[0], parts[1]
        elif len(lines) >= 3:
            buyer_name = lines[0]
            listing_title = lines[1].lstrip("·• ").strip()

        if not buyer_name or not message_text:
            return None

        digest = hashlib.sha256(f"{thread_id}|{buyer_name}|{message_text}".encode("utf-8")).hexdigest()[:16]
        return IncomingMessage(
            thread_id=thread_id,
            buyer_name=buyer_name,
            listing_title=listing_title,
            message_text=message_text,
            message_id=f"{thread_id}:{digest}",
            received_at=datetime.now(timezone.utc).isoformat(),
        )

    async def _confirm_skip_pin_restore(self, page: Any) -> bool:
        """Click the visible "Don't restore messages" button in Messenger's confirmation dialog."""
        confirm_selectors = (
            '[role="dialog"] [role="button"]:has-text("Don\'t restore messages")',
            '[role="dialog"] button:has-text("Don\'t restore messages")',
            '[role="dialog"] [role="button"]:has-text("Continue without restoring")',
        )
        for selector in confirm_selectors:
            try:
                loc = page.locator(selector)
                count = await loc.count()
                for idx in range(count - 1, -1, -1):
                    btn = loc.nth(idx)
                    try:
                        if await btn.is_visible(timeout=300):
                            await btn.click(force=True, timeout=2000)
                            return True
                    except Exception:
                        continue
            except Exception:
                continue

        evaluate_fn = getattr(page, "evaluate", None)
        if callable(evaluate_fn):
            try:
                return bool(
                    await evaluate_fn(
                        """() => {
                            const dialogs = Array.from(document.querySelectorAll('[role="dialog"]'));
                            for (const dlg of dialogs) {
                                const text = (dlg.innerText || '').toLowerCase();
                                if (!text.includes('continue without restoring') && !text.includes("don't restore messages")) {
                                    continue;
                                }
                                const btns = Array.from(dlg.querySelectorAll('[role="button"], button'));
                                const visibleMatches = btns.filter(b => {
                                    const label = ((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')).toLowerCase();
                                    if (!label.includes("don't restore") && !label.includes('continue without restoring')) {
                                        return false;
                                    }
                                    const st = getComputedStyle(b);
                                    const r = b.getBoundingClientRect();
                                    return st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity) > 0 && r.width > 0 && r.height > 0;
                                });
                                if (visibleMatches.length > 0) {
                                    visibleMatches[visibleMatches.length - 1].click();
                                    return true;
                                }
                            }
                            return false;
                        }"""
                    )
                )
            except Exception:
                pass
        return False

    async def _dismiss_messenger_pin_dialog(self, page: Any) -> bool:
        """Dismiss Messenger's 2-step E2EE PIN restore dialog if present (not a login modal).

        Facebook Messenger shows "Enter your PIN to restore your chats"; clicking Close
        opens a confirmation modal ("Continue without restoring?") with a hidden and a
        visible "Don't restore messages" button. Pressing Escape cancels the confirmation
        and leaves the PIN modal blocking Marketplace thread hydration.

        Returns True if a PIN / confirmation / loading dialog was detected and acted on.
        """
        # Step 1: If the "Continue without restoring?" confirmation dialog is already open, confirm it.
        if await self._confirm_skip_pin_restore(page):
            await asyncio.sleep(0.5)
            return True

        evaluate_fn = getattr(page, "evaluate", None)
        if callable(evaluate_fn):
            try:
                has_pin_dialog = bool(
                    await evaluate_fn(
                        """() => {
                            const dialogs = Array.from(document.querySelectorAll('[role="dialog"]'));
                            for (const dlg of dialogs) {
                                const aria = (dlg.getAttribute('aria-label') || '').toLowerCase();
                                const text = (dlg.innerText || '').toLowerCase();
                                if (aria.includes('notifications')) continue;
                                if (text.includes('log in') || dlg.querySelector('input[type="password"]')) continue;
                                if (
                                    text.includes('enter your pin')
                                    || text.includes('restore your chats')
                                    || text.includes('end-to-end')
                                    || text.includes('one-time code')
                                    || aria.includes('loading')
                                ) {
                                    return true;
                                }
                            }
                            return false;
                        }"""
                    )
                )
                if not has_pin_dialog:
                    return False

                # Step 2: Click the visible Close button on the PIN dialog via Playwright first
                clicked_close = False
                try:
                    close_loc = page.locator(
                        '[role="dialog"] [aria-label="Close"], [role="dialog"] [aria-label="Close dialog"]'
                    )
                    count = await close_loc.count()
                    for idx in range(count - 1, -1, -1):
                        btn = close_loc.nth(idx)
                        try:
                            if await btn.is_visible(timeout=300):
                                await btn.click(force=True, timeout=2000)
                                clicked_close = True
                                break
                        except Exception:
                            continue
                except Exception:
                    pass

                if not clicked_close:
                    await evaluate_fn(
                        """() => {
                            const dialogs = Array.from(document.querySelectorAll('[role="dialog"]'));
                            for (const dlg of dialogs) {
                                const aria = (dlg.getAttribute('aria-label') || '').toLowerCase();
                                const text = (dlg.innerText || '').toLowerCase();
                                if (aria.includes('notifications')) continue;
                                if (text.includes('log in') || dlg.querySelector('input[type="password"]')) continue;
                                const closeBtns = Array.from(dlg.querySelectorAll(
                                    '[aria-label="Close"], [aria-label="Close dialog"], [role="button"][aria-label*="Close" i]'
                                ));
                                if (closeBtns.length > 0) {
                                    closeBtns[closeBtns.length - 1].click();
                                    return true;
                                }
                            }
                            return false;
                        }"""
                    )

                await asyncio.sleep(0.6)
                if await self._confirm_skip_pin_restore(page):
                    await asyncio.sleep(0.5)
                return True
            except Exception:
                pass

        # Fallback for test fakes without page.evaluate
        try:
            close_btn = page.locator(
                '[role="dialog"] [aria-label="Close"], [role="dialog"] [aria-label="Close dialog"]'
            ).first
            if await close_btn.count() > 0:
                try:
                    await close_btn.click(force=True, timeout=1500)
                except Exception:
                    pass
                return True
        except Exception:
            pass
        return False

    async def _open_messenger_marketplace_folder(self, page: Any) -> bool:
        """Open the Marketplace sub-folder inside Messenger (/messages/t/) if present."""
        evaluate_fn = getattr(page, "evaluate", None)
        if not callable(evaluate_fn):
            return False

        # Dismiss any PIN dialog already visible before clicking Marketplace
        for _ in range(3):
            if not await self._dismiss_messenger_pin_dialog(page):
                break
            await asyncio.sleep(0.3)

        try:
            mkt_btn = page.locator(
                '[role="grid"] [role="button"]:has-text("Marketplace"), '
                '[role="navigation"] [role="button"]:has-text("Marketplace")'
            ).first
            if await mkt_btn.count() <= 0:
                return False
            btn_eval = getattr(mkt_btn, "evaluate", None)
            if callable(btn_eval):
                await btn_eval("el => el.click()")
            else:
                await mkt_btn.click(force=True, timeout=3000)

            # Wait for Marketplace folder hydration while dismissing any late-mounting
            # E2EE PIN restore dialog ("Enter your PIN to restore your chats" ->
            # "Don't restore messages") that otherwise freezes virtualized rows at ~4.
            prev_count = -1
            stable_ticks = 0
            for _ in range(12):
                await asyncio.sleep(0.5)
                if await self._dismiss_messenger_pin_dialog(page):
                    stable_ticks = 0
                    continue
                try:
                    visible_count = await evaluate_fn(
                        """() => {
                            return Array.from(document.querySelectorAll('a[href*="/t/"]'))
                                .filter(a => {
                                    const r = a.getBoundingClientRect();
                                    const txt = (a.innerText || '').trim();
                                    return r.width > 0 && r.height > 0 && txt.length > 0 && txt !== 'Chats';
                                }).length;
                        }"""
                    )
                except Exception:
                    visible_count = -1
                if isinstance(visible_count, int) and visible_count >= 5:
                    if visible_count == prev_count:
                        stable_ticks += 1
                        if stable_ticks >= 2:
                            break
                    else:
                        prev_count = visible_count
                        stable_ticks = 0
            return True
        except Exception as exc:
            logger.debug("Could not open Messenger Marketplace folder: %s", exc)
            return False

    async def _extract_visible_marketplace_folder_threads(
        self,
        page: Any,
        scroll_steps: int = 4,
    ) -> list[IncomingMessage]:
        """Extract visible Marketplace buyer threads across virtualized scroll steps."""
        evaluate_fn = getattr(page, "evaluate", None)
        if not callable(evaluate_fn):
            return []

        if await self._dismiss_messenger_pin_dialog(page):
            await asyncio.sleep(0.8)

        seen_threads: set[str] = set()
        messages: list[IncomingMessage] = []

        for step in range(max(1, scroll_steps)):
            try:
                raw_items = await evaluate_fn(
                    """() => {
                        return Array.from(document.querySelectorAll('a[href*="/t/"]'))
                            .map(a => {
                                const rect = a.getBoundingClientRect();
                                return {
                                    href: a.getAttribute('href') || '',
                                    text: (a.innerText || '').trim(),
                                    visible: rect.width > 0 && rect.height > 0,
                                };
                            })
                            .filter(item => item.visible && item.text.length > 0);
                    }"""
                )
            except Exception as exc:
                logger.debug("Failed to evaluate visible Marketplace folder threads: %s", exc)
                break

            if isinstance(raw_items, list):
                for item in raw_items[:60]:
                    if not isinstance(item, dict) or item.get("visible") is False:
                        continue
                    href = str(item.get("href") or "")
                    raw_text = str(item.get("text") or "")
                    match = _THREAD_ID_RE.search(href)
                    if not match:
                        continue
                    thread_id = match.group(1)
                    if thread_id in seen_threads:
                        continue
                    parsed = self._parse_thread_preview(thread_id, raw_text)
                    if parsed is not None:
                        seen_threads.add(thread_id)
                        messages.append(parsed)

            if step + 1 < scroll_steps:
                try:
                    scrolled = await evaluate_fn(
                        """() => {
                            let moved = false;
                            document.querySelectorAll('[role="grid"], [role="navigation"], div').forEach(el => {
                                const r = el.getBoundingClientRect();
                                if (r.width > 180 && r.width < 520 && el.scrollHeight > el.clientHeight + 40) {
                                    const before = el.scrollTop;
                                    el.scrollTop = Math.min(el.scrollTop + 600, el.scrollHeight);
                                    if (el.scrollTop > before) moved = true;
                                }
                            });
                            return moved;
                        }"""
                    )
                    if not scrolled:
                        break
                    await asyncio.sleep(1.0)
                except Exception:
                    break

        return messages

    async def _extract_marketplace_inbox_buttons(self, page: Any) -> list[IncomingMessage]:
        """Fallback extraction for /marketplace/inbox/ [role='main'] buyer thread buttons."""
        seen_threads: set[str] = set()
        messages: list[IncomingMessage] = []
        try:
            locator = page.locator('[role="main"] [role="button"]')
            count = await locator.count()
        except Exception:
            return []

        for idx in range(min(count, 40)):
            try:
                raw_text = (await locator.nth(idx).inner_text() or "").strip()
            except Exception:
                continue
            if "·" not in raw_text:
                continue
            lines = [
                l.strip()
                for l in raw_text.splitlines()
                if l.strip() and not _INBOX_NOISE_LINE_RE.match(l.strip())
            ]
            if len(lines) < 3:
                continue
            buyer_part = lines[0]
            listing_part = lines[1].lstrip("·• ").strip()
            synth_key = hashlib.sha256(f"{buyer_part}|{listing_part}".encode("utf-8")).hexdigest()[:12]
            thread_id = f"mkt_{synth_key}"
            if thread_id in seen_threads:
                continue
            parsed = self._parse_thread_preview(thread_id, raw_text)
            if parsed is not None:
                seen_threads.add(thread_id)
                messages.append(parsed)
        return messages

    async def _extract_inbox_threads(self, page: Any) -> list[IncomingMessage]:
        selectors = (
            'a[href*="/messages/t/"]',
            'a[href*="/messages/e2ee/t/"]',
            'a[href*="/marketplace/inbox/"]',
            '[role="row"] a[href*="/t/"]',
        )
        seen_threads: set[str] = set()
        messages: list[IncomingMessage] = []

        for selector in selectors:
            try:
                locator = page.locator(selector)
                count = await locator.count()
            except Exception:
                continue

            if count <= 0:
                continue

            for idx in range(min(count, 80)):
                try:
                    item = locator.nth(idx)
                    href = await item.get_attribute("href") or ""
                    match = _THREAD_ID_RE.search(href)
                    if not match:
                        continue
                    thread_id = match.group(1)
                    if thread_id in seen_threads:
                        continue
                    raw_text = await item.inner_text()
                    parsed = self._parse_thread_preview(thread_id, raw_text)
                    if parsed is not None:
                        seen_threads.add(thread_id)
                        messages.append(parsed)
                except Exception as exc:
                    logger.debug("Skipping unreadable inbox row %d: %s", idx, exc)
                    continue

            if messages:
                break

        return messages

    async def poll_marketplace_messages(self) -> list[IncomingMessage]:
        """Poll Facebook Marketplace inbox for recent inbound buyer messages.

        Serialized via ``self._lock`` so polling never collides with publishing
        or sending replies on the shared persistent Chromium profile.

        Raises ``FacebookAuthError`` if the Facebook session is missing, expired,
        or redirected to a login/checkpoint screen.
        """
        async with self._lock:
            try:
                context = await self._ensure_context(headless=self.settings.fb_headless)
                if not await self._has_auth_cookies(context):
                    raise FacebookAuthError(DEFAULT_AUTH_ERROR_MSG)

                page = await self._get_page(context)
                fallback_inbox_messages: list[IncomingMessage] = []

                for inbox_url in (FB_MARKETPLACE_INBOX_URL, FB_MESSAGES_BASE_URL):
                    try:
                        await page.goto(inbox_url, wait_until="domcontentloaded", timeout=30000)
                        await self._human_delay()
                    except Exception as exc:
                        logger.warning("Failed to open %s: %s", inbox_url, exc)
                        continue

                    if not await self._has_auth_cookies(context):
                        raise FacebookAuthError(DEFAULT_AUTH_ERROR_MSG)

                    logged_out, reason = await self._is_logged_out_or_checkpoint(page)
                    if logged_out:
                        logger.warning("Messenger poll failed due to auth redirect: %s", reason)
                        raise FacebookAuthError(reason or DEFAULT_AUTH_ERROR_MSG)

                    wait_for_selector = getattr(page, "wait_for_selector", None)
                    if callable(wait_for_selector):
                        try:
                            await wait_for_selector(
                                '[role="grid"], [role="navigation"][aria-label="Thread list"], '
                                'a[href*="/messages/t/"], [role="main"] [role="button"]',
                                timeout=10000,
                            )
                            await asyncio.sleep(1.5)
                        except Exception:
                            pass

                    if inbox_url == FB_MESSAGES_BASE_URL:
                        if await self._open_messenger_marketplace_folder(page):
                            folder_messages = await self._extract_visible_marketplace_folder_threads(page)
                            if folder_messages:
                                return folder_messages

                    messages = await self._extract_inbox_threads(page)
                    if messages:
                        return messages

                    if inbox_url == FB_MARKETPLACE_INBOX_URL and not fallback_inbox_messages:
                        fallback_inbox_messages = await self._extract_marketplace_inbox_buttons(page)

                return fallback_inbox_messages
            except FacebookAuthError:
                raise
            except Exception as exc:
                logger.warning("Error polling Marketplace messages: %s", exc)
                return []

    async def send_messenger_reply(self, thread_id: str, reply_text: str) -> PublishResult:
        """Send a reply to a Facebook Messenger / Marketplace thread."""
        async with self._lock:
            page: Any | None = None
            thread_url = f"{FB_MESSAGES_BASE_URL}{thread_id}"
            try:
                context = await self._ensure_context(headless=self.settings.fb_headless)
                page = await self._get_page(context)

                await page.goto(thread_url, wait_until="domcontentloaded", timeout=30000)
                await self._human_delay()

                logged_out, reason = await self._is_logged_out_or_checkpoint(page)
                if not logged_out and not await self._has_auth_cookies(context):
                    logged_out = True
                    reason = DEFAULT_AUTH_ERROR_MSG
                if logged_out:
                    screenshot = await self._capture_screenshot(page, prefix="fb_messenger_auth")
                    return PublishResult(
                        success=False,
                        error=reason or DEFAULT_AUTH_ERROR_MSG,
                        screenshot_path=screenshot,
                    )

                composer_candidates = [
                    lambda: page.get_by_role("textbox", name=re.compile(r"message", re.IGNORECASE)).first,
                    lambda: page.locator('div[role="textbox"][contenteditable="true"]').first,
                    lambda: page.locator('[aria-label*="Message" i][contenteditable="true"]').first,
                    lambda: page.locator('textarea[placeholder*="Message" i]').first,
                ]
                composer = await self._first_visible_locator(page, composer_candidates, timeout_ms=4000)
                if composer is None:
                    raise RuntimeError(f"Could not locate Messenger reply input for thread '{thread_id}'.")

                await composer.click()
                await self._human_delay()
                try:
                    await composer.fill(reply_text)
                except Exception:
                    await page.keyboard.type(reply_text)
                await self._human_delay()
                await page.keyboard.press("Enter")
                await self._human_delay()

                return PublishResult(success=True, listing_url=thread_url)

            except Exception as exc:
                logger.exception("Failed to send Messenger reply to thread %s", thread_id)
                screenshot = (
                    await self._capture_screenshot(page, prefix="fb_messenger_error")
                    if page is not None
                    else None
                )
                return PublishResult(
                    success=False,
                    error=str(exc),
                    screenshot_path=screenshot,
                )

    is_marketplace_item_url = staticmethod(is_marketplace_item_url)
    _parse_price_aud = staticmethod(_parse_price_aud)
    _parse_listed_at = staticmethod(_parse_listed_at)

    async def _get_meta_content(self, page: Any, selector: str) -> str:
        try:
            locator = page.locator(selector).first
            if await locator.count() > 0:
                content = await locator.get_attribute("content")
                return (content or "").strip()
        except Exception:
            pass
        return ""

    async def _extract_listing_title(self, page: Any) -> str:
        generic_titles = {"facebook", "marketplace", "facebook marketplace", "notifications", "chats"}
        for selector in ('[role="main"] h1', "h1"):
            try:
                locator = page.locator(selector)
                count = await locator.count()
                for idx in range(min(count, 5)):
                    text = (await locator.nth(idx).inner_text() or "").strip()
                    if text and text.lower() not in generic_titles:
                        return text
            except Exception:
                continue

        og_title = await self._get_meta_content(page, 'meta[property="og:title"]')
        if og_title:
            cleaned = re.sub(
                r"\s*[\|\-–]\s*Facebook(?:\s+Marketplace)?\s*$",
                "",
                og_title,
                flags=re.IGNORECASE,
            ).strip()
            if cleaned and cleaned.lower() not in generic_titles:
                return cleaned

        try:
            page_title = (await page.title() or "").strip()
            cleaned = re.sub(
                r"\s*[\|\-–]\s*Facebook(?:\s+Marketplace)?\s*$",
                "",
                page_title,
                flags=re.IGNORECASE,
            ).strip()
            if cleaned and cleaned.lower() not in generic_titles:
                return cleaned
        except Exception:
            pass

        return ""

    async def _extract_listing_images(self, page: Any, max_images: int = 3) -> list[str]:
        urls: list[str] = []
        seen: set[str] = set()
        selectors = (
            '[role="main"] img[src*="scontent"]',
            '[role="main"] img[src*="fbcdn"]',
            '[role="main"] img',
            'img[src*="scontent"]',
        )
        for selector in selectors:
            try:
                locator = page.locator(selector)
                count = await locator.count()
            except Exception:
                continue

            if count <= 0:
                continue

            for idx in range(min(count, 20)):
                if len(urls) >= max_images:
                    return urls
                try:
                    src = (await locator.nth(idx).get_attribute("src") or "").strip()
                except Exception:
                    continue
                if not src or not src.startswith(("http://", "https://")):
                    continue
                lower = src.lower()
                if any(skip in lower for skip in ("emoji.php", "rsrc.php", "/static/", "1x1")):
                    continue
                if src not in seen:
                    seen.add(src)
                    urls.append(src)

            if urls:
                break

        if len(urls) < max_images:
            og_image = await self._get_meta_content(page, 'meta[property="og:image"]')
            if og_image and og_image.startswith(("http://", "https://")) and og_image not in seen:
                urls.append(og_image)

        return urls[:max_images]

    @staticmethod
    def _parse_listing_text_fields(raw_text: str, title: str = "") -> dict[str, str]:
        """Parse price, condition, location, description, and seller_name from main listing text."""
        lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
        result = {
            "price_text": "",
            "condition": "",
            "location": "",
            "description": "",
            "seller_name": "",
        }
        if not lines:
            return result

        title_lower = title.strip().lower()

        # 1. Price text: first short line that parses as an AUD price or Free
        for line in lines[:12]:
            if title_lower and line.lower() == title_lower:
                continue
            if len(line) <= 40 and _parse_price_aud(line) is not None:
                result["price_text"] = line
                break

        # 2. Location: "Listed ... in <Location>", "Location" label, or AU suburb/state line
        for idx, line in enumerate(lines):
            listed_match = _LISTED_IN_RE.search(line)
            if listed_match:
                result["location"] = listed_match.group(1).strip(" .·-")
                break
            if line.lower() == "location" and idx + 1 < len(lines):
                result["location"] = lines[idx + 1]
                break
        if not result["location"]:
            for line in lines[:20]:
                if len(line) <= 50 and _AU_LOCATION_RE.match(line):
                    result["location"] = line
                    break

        # 3. Condition: "Condition" label followed by value, or standalone condition line
        for idx, line in enumerate(lines):
            if line.lower() == "condition" and idx + 1 < len(lines):
                result["condition"] = lines[idx + 1]
                break
            cond_kv = re.match(r"^condition\s*:\s*(.+)$", line, re.IGNORECASE)
            if cond_kv:
                result["condition"] = cond_kv.group(1).strip()
                break
            if _CONDITION_LINE_RE.match(line):
                result["condition"] = line
                break

        # 4. Seller name: line after "Seller information"
        seller_section_idx: int | None = None
        for idx, line in enumerate(lines):
            if line.lower() in ("seller information", "seller details"):
                seller_section_idx = idx
                for candidate in lines[idx + 1 : idx + 4]:
                    cand_lower = candidate.lower()
                    if cand_lower in ("seller details", "seller information", "follow", "message"):
                        continue
                    if cand_lower.startswith("joined facebook"):
                        continue
                    result["seller_name"] = candidate
                    break
                if result["seller_name"]:
                    break

        # 5. Description: lines under "Details" / "Description" up to seller/footer markers
        desc_start_idx: int | None = None
        for idx, line in enumerate(lines):
            if line.lower() in ("details", "description", "seller's description"):
                desc_start_idx = idx + 1
                break

        if desc_start_idx is not None:
            desc_end = (
                seller_section_idx
                if (seller_section_idx is not None and seller_section_idx > desc_start_idx)
                else len(lines)
            )
            skip_exact = {
                "condition",
                "location",
                "details",
                "description",
                "see more",
                "see less",
                "message",
                "save",
                "share",
                "send seller a message",
                "location is approximate",
                result["condition"].lower(),
                result["location"].lower(),
                result["price_text"].lower(),
                title_lower,
            }
            desc_lines: list[str] = []
            for line in lines[desc_start_idx:desc_end]:
                lower = line.lower()
                if lower in ("ads", "sponsored"):
                    break
                if lower in skip_exact or "location is approximate" in lower:
                    continue
                if lower.startswith(("listed ", "send ", "hi, is this still available")):
                    continue
                if re.match(r"^condition\s*:", lower):
                    continue
                desc_lines.append(line)
            if desc_lines:
                result["description"] = "\n".join(desc_lines).strip()

        return result

    async def fetch_marketplace_listing(self, url: str) -> ScrapedListing:
        """Scrape a Facebook Marketplace item listing using the shared Playwright profile.

        Serialized via ``self._lock`` so scraping never collides with publishing
        or Messenger polling.
        """
        cleaned_url = (url or "").strip()
        if not is_marketplace_item_url(cleaned_url):
            return ScrapedListing(
                url=cleaned_url,
                error="Not a valid Facebook Marketplace item URL.",
            )

        is_share_link = is_facebook_share_url(cleaned_url)

        async with self._lock:
            try:
                context = await self._ensure_context(headless=self.settings.fb_headless)
                page = await self._get_page(context)

                await page.goto(cleaned_url, wait_until="domcontentloaded", timeout=30000)
                if is_share_link:
                    current_url = (getattr(page, "url", "") or "").strip()
                    if not _MARKETPLACE_ITEM_URL_RE.match(current_url):
                        try:
                            await page.wait_for_url(
                                re.compile(r"/marketplace/item/", re.IGNORECASE),
                                timeout=5000,
                            )
                        except Exception:
                            pass
                await self._human_delay()

                logged_out, reason = await self._is_logged_out_or_checkpoint(page)
                if logged_out:
                    return ScrapedListing(
                        url=cleaned_url,
                        error=reason or "Facebook authentication required. Run './start.sh --login' to log in.",
                    )

                current_url = (getattr(page, "url", "") or "").strip()
                resolved_url = (
                    current_url
                    if _MARKETPLACE_ITEM_URL_RE.match(current_url)
                    else cleaned_url
                )
                if is_share_link and not _MARKETPLACE_ITEM_URL_RE.match(current_url):
                    return ScrapedListing(
                        url=current_url or cleaned_url,
                        error="This Facebook share link did not resolve to a Marketplace listing.",
                    )

                main_text = ""
                for container_selector in ('[role="main"]', "body"):
                    try:
                        container = page.locator(container_selector).first
                        if await container.count() > 0:
                            main_text = (await container.inner_text() or "").strip()
                            if main_text:
                                break
                    except Exception:
                        continue

                title = await self._extract_listing_title(page)

                # Detect unavailable / removed listings
                combined_check = f"{title}\n{main_text}".lower()
                if any(marker in combined_check for marker in _UNAVAILABLE_MARKERS):
                    return ScrapedListing(
                        url=resolved_url,
                        error="This Facebook Marketplace listing is unavailable or has been removed.",
                    )

                parsed = self._parse_listing_text_fields(main_text, title=title)
                price_text = parsed["price_text"]
                condition = parsed["condition"]
                location = parsed["location"]
                description = parsed["description"]
                seller_name = parsed["seller_name"]

                # Fallback seller name via profile link if not found in text
                if not seller_name:
                    try:
                        seller_loc = page.locator('a[href*="/marketplace/profile/"]').first
                        if await seller_loc.count() > 0:
                            seller_name = (await seller_loc.inner_text() or "").strip()
                    except Exception:
                        pass

                # Fallback description & price from meta og:description / description
                og_desc = await self._get_meta_content(page, 'meta[property="og:description"]')
                if not og_desc:
                    og_desc = await self._get_meta_content(page, 'meta[name="description"]')

                if not description and og_desc:
                    description = og_desc

                if not price_text:
                    # Check meta product:price:amount or og:description / og:title
                    meta_price = await self._get_meta_content(page, 'meta[property="product:price:amount"]')
                    if meta_price:
                        price_text = f"${meta_price}" if not meta_price.startswith("$") else meta_price
                    elif og_desc and _parse_price_aud(og_desc) is not None:
                        match = _PRICE_AUD_RE.search(og_desc)
                        price_text = match.group(0) if match else ("Free" if re.search(r"\bfree\b", og_desc, re.IGNORECASE) else "")

                asking_price = _parse_price_aud(price_text)
                image_urls = await self._extract_listing_images(page, max_images=3)

                if not title and asking_price is None and not description:
                    return ScrapedListing(
                        url=resolved_url,
                        error="Could not extract listing details from this Facebook Marketplace page.",
                    )

                return ScrapedListing(
                    url=resolved_url,
                    title=title,
                    asking_price=asking_price,
                    price_text=price_text,
                    condition=condition,
                    location=location,
                    description=description,
                    seller_name=seller_name,
                    image_urls=image_urls,
                    error=None,
                )
            except Exception as exc:
                logger.warning("Failed to fetch Marketplace listing %s: %s", cleaned_url, exc)
                return ScrapedListing(
                    url=cleaned_url,
                    error=f"Failed to fetch Marketplace listing: {exc}",
                )

    @staticmethod
    def _normalize_item_url(href: str) -> str | None:
        """Normalize a relative or absolute Marketplace item href to a canonical URL."""
        if not href:
            return None
        match = _ITEM_ID_RE.search(href)
        if not match:
            return None
        item_id = match.group(1).strip()
        if not item_id:
            return None
        return f"https://www.facebook.com/marketplace/item/{item_id}/"

    @staticmethod
    def _parse_selling_card(raw_text: str) -> dict[str, Any] | None:
        """Parse a listing card from /marketplace/you/selling into title, price, and status."""
        lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
        if not lines:
            return None

        status = "active"
        for line in lines:
            if _SOLD_OR_OOS_LINE_RE.match(line):
                lower = line.lower()
                if "sold" in lower:
                    status = "sold"
                elif "draft" in lower:
                    status = "draft"
                else:
                    status = "out_of_stock"
                break

        price: int | None = None
        price_line_idx: int | None = None
        for idx, line in enumerate(lines):
            if len(line) <= 40:
                if _PRICE_AUD_RE.search(line) or _PRICE_AUD_SUFFIX_RE.search(line):
                    parsed = _parse_price_aud(line)
                    if parsed is not None:
                        price = parsed
                        price_line_idx = idx
                        break
                elif line.lower() == "free":
                    price = 0
                    price_line_idx = idx
                    break

        title = ""
        for idx, line in enumerate(lines):
            if idx == price_line_idx:
                continue
            if _SOLD_OR_OOS_LINE_RE.match(line) or _SELLING_META_LINE_RE.match(line):
                continue
            title = line
            break

        if not title:
            return None

        return {
            "title": title,
            "price": price if price is not None else 0,
            "status": status,
            "listed_at": _parse_listed_at(raw_text),
        }

    @staticmethod
    def _parse_selling_aria_label(aria_label: str, raw_text: str = "") -> dict[str, Any] | None:
        """Parse a modern Facebook /marketplace/you/selling button card's aria-label.

        Example aria-label:
        "Balenciaga Boots, AU$350, original price AU$390, In stock, Listed on 03/12, Listed on Marketplace, 4 clicks on listing"
        """
        cleaned = (aria_label or "").strip()
        if not cleaned:
            return None
        if _SELLING_ACTION_ARIA_PREFIX_RE.match(cleaned):
            return None
        if not _SELLING_STATUS_ARIA_MARKER_RE.search(cleaned):
            return None

        lower = cleaned.lower()
        if re.search(r",\s*out\s+of\s+stock\b", lower):
            status = "out_of_stock"
        elif re.search(r",\s*(?:marked\s+as\s+)?sold\b", lower):
            status = "sold"
        elif re.search(r",\s*draft\b", lower):
            status = "draft"
        else:
            status = "active"

        title = ""
        price: int | None = None
        split_match = _SELLING_ARIA_PRICE_SPLIT_RE.search(cleaned)
        if split_match:
            title = cleaned[: split_match.start()].strip()
            price_tail = cleaned[split_match.end() :].strip()
            price = _parse_price_aud(price_tail)

        # Fallback to raw_text if aria-label lacked a price delimiter
        if (not title or price is None) and raw_text:
            fallback = FBMarketplaceClient._parse_selling_card(raw_text)
            if fallback is not None:
                if not title:
                    title = fallback["title"]
                if price is None:
                    price = fallback["price"]

        if not title:
            return None

        listed_at = _parse_listed_at(cleaned)
        if listed_at is None and raw_text:
            listed_at = _parse_listed_at(raw_text)

        return {
            "title": title,
            "price": price if price is not None else 0,
            "status": status,
            "listed_at": listed_at,
        }

    async def _scroll_selling_page(self, page: Any, max_scrolls: int = 10) -> None:
        """Scroll /marketplace/you/selling (window and scrollable containers) until cards stabilize."""
        evaluate_fn = getattr(page, "evaluate", None)
        if not callable(evaluate_fn):
            return

        last_count = -1
        stable_rounds = 0
        for _ in range(max_scrolls):
            try:
                count = await evaluate_fn(
                    """() => {
                        window.scrollTo(0, document.body.scrollHeight);
                        window.scrollBy(0, 1500);
                        document.querySelectorAll('div').forEach(d => {
                            if (d.scrollHeight > d.clientHeight + 200) {
                                d.scrollTop = d.scrollHeight;
                            }
                        });
                        const main = document.querySelector('[role="main"]') || document.body;
                        return main.querySelectorAll('[role="button"][aria-label*="Listed on"], a[href*="/marketplace/item/"]').length;
                    }"""
                )
            except Exception:
                break

            if isinstance(count, int):
                if count == last_count:
                    stable_rounds += 1
                    if stable_rounds >= 3:
                        break
                else:
                    stable_rounds = 0
                    last_count = count
            await asyncio.sleep(1.3)

    async def fetch_my_listings(self) -> list[dict[str, Any]]:
        """Scrape the user's active Facebook Marketplace listings from /marketplace/you/selling.

        Serialized via ``self._lock``. Raises ``FacebookAuthError`` if not logged in.
        """
        async with self._lock:
            page: Any | None = None
            gql_url_map: dict[str, str] = {}
            gql_tasks: list[asyncio.Task[Any]] = []
            response_handler: Callable[[Any], None] | None = None
            try:
                context = await self._ensure_context(headless=self.settings.fb_headless)
                if not await self._has_auth_cookies(context):
                    raise FacebookAuthError(DEFAULT_AUTH_ERROR_MSG)

                page = await self._get_page(context)

                # Listen for GraphQL responses that include numeric listing IDs alongside titles
                on_fn = getattr(page, "on", None)
                if callable(on_fn):
                    async def _process_graphql_response(response: Any) -> None:
                        try:
                            resp_url = str(getattr(response, "url", "") or "").lower()
                            if "graphql" not in resp_url:
                                return
                            text_fn = getattr(response, "text", None)
                            if not callable(text_fn):
                                return
                            body = await text_fn()
                            _extract_listing_urls_from_text(body, gql_url_map)
                        except Exception:
                            return

                    def _on_response(response: Any) -> None:
                        resp_url = str(getattr(response, "url", "") or "").lower()
                        if "graphql" not in resp_url:
                            return
                        try:
                            gql_tasks.append(asyncio.create_task(_process_graphql_response(response)))
                        except RuntimeError:
                            pass

                    response_handler = _on_response
                    on_fn("response", response_handler)

                await page.goto(FB_MARKETPLACE_SELLING_URL, wait_until="domcontentloaded", timeout=30000)
                await self._human_delay()

                if not await self._has_auth_cookies(context):
                    raise FacebookAuthError(DEFAULT_AUTH_ERROR_MSG)

                logged_out, reason = await self._is_logged_out_or_checkpoint(page)
                if logged_out:
                    raise FacebookAuthError(reason or DEFAULT_AUTH_ERROR_MSG)

                # Wait for async React hydration of selling cards (live Playwright only)
                wait_for_selector = getattr(page, "wait_for_selector", None)
                if callable(wait_for_selector):
                    try:
                        await wait_for_selector(
                            '[role="main"] a[href*="/marketplace/item/"], '
                            '[role="main"] [role="button"][aria-label*="Listed on"], '
                            '[role="main"] [role="button"][aria-label*="In stock"]',
                            timeout=12000,
                        )
                    except Exception:
                        pass
                    await self._scroll_selling_page(page)

                if gql_tasks:
                    await asyncio.gather(*gql_tasks, return_exceptions=True)

                # Extract initial SSR-hydrated listing IDs from <script type="application/json">
                # (takes priority over later scrolled GraphQL batches for newest active items)
                title_to_url: dict[str, str] = {}
                evaluate_fn = getattr(page, "evaluate", None)
                if callable(evaluate_fn):
                    try:
                        script_payloads = await evaluate_fn(
                            """() => {
                                return Array.from(document.querySelectorAll('script[type="application/json"]'))
                                    .map(s => s.textContent || '')
                                    .filter(t => t.includes('marketplace_listing_title')
                                        || t.includes('MarketplaceListing')
                                        || t.includes('GroupCommerceProductItem'));
                            }"""
                        )
                        if isinstance(script_payloads, list):
                            for payload_text in script_payloads:
                                if isinstance(payload_text, str):
                                    _extract_listing_urls_from_text(payload_text, title_to_url)
                    except Exception as exc:
                        logger.debug("Failed to inspect embedded JSON listing IDs: %s", exc)

                for norm_title, item_url in gql_url_map.items():
                    title_to_url.setdefault(norm_title, item_url)

                # Strategy 1: Anchor cards with direct /marketplace/item/<id> hrefs
                selectors = (
                    '[role="main"] a[href*="/marketplace/item/"]',
                    'a[href*="/marketplace/item/"]',
                )
                seen_urls: set[str] = set()
                listings: list[dict[str, Any]] = []

                for selector in selectors:
                    try:
                        locator = page.locator(selector)
                        count = await locator.count()
                    except Exception:
                        continue

                    if count <= 0:
                        continue

                    for idx in range(min(count, 100)):
                        try:
                            el = locator.nth(idx)
                            href = (await el.get_attribute("href") or "").strip()
                            listing_url = self._normalize_item_url(href)
                            if not listing_url or listing_url in seen_urls:
                                continue

                            raw_text = (await el.inner_text() or "").strip()
                            parsed = self._parse_selling_card(raw_text)
                            if parsed is None:
                                continue
                            if parsed["status"] in ("sold", "out_of_stock", "draft"):
                                seen_urls.add(listing_url)
                                continue

                            seen_urls.add(listing_url)
                            listings.append(
                                {
                                    "title": parsed["title"],
                                    "price": parsed["price"],
                                    "listing_url": listing_url,
                                    "currency": self.settings.currency,
                                    "location": self.settings.default_location,
                                    "listed_at": parsed.get("listed_at"),
                                }
                            )
                        except Exception as exc:
                            logger.debug("Skipping unreadable selling listing card %d: %s", idx, exc)
                            continue

                    if listings or seen_urls:
                        return listings

                # Strategy 2: Modern Facebook selling cards rendered as div[role="button"][aria-label]
                seen_keys: set[tuple[str, int]] = set()
                try:
                    btn_locator = page.locator('[role="main"] [role="button"][aria-label]')
                    btn_count = await btn_locator.count()
                except Exception:
                    btn_count = 0

                for idx in range(min(btn_count, 300)):
                    try:
                        btn = btn_locator.nth(idx)
                        aria_label = (await btn.get_attribute("aria-label") or "").strip()
                        if not aria_label:
                            continue
                        raw_text = ""
                        try:
                            raw_text = (await btn.inner_text() or "").strip()
                        except Exception:
                            pass
                        parsed = self._parse_selling_aria_label(aria_label, raw_text=raw_text)
                        if parsed is None:
                            continue
                        key = (parsed["title"].lower(), int(parsed["price"]))
                        if key in seen_keys:
                            continue
                        seen_keys.add(key)
                        if parsed["status"] in ("sold", "out_of_stock", "draft"):
                            continue

                        listing_url = title_to_url.get(_normalize_listing_title(parsed["title"]), "")
                        listings.append(
                            {
                                "title": parsed["title"],
                                "price": parsed["price"],
                                "listing_url": listing_url,
                                "currency": self.settings.currency,
                                "location": self.settings.default_location,
                                "listed_at": parsed.get("listed_at"),
                            }
                        )
                    except Exception as exc:
                        logger.debug("Skipping unreadable selling button card %d: %s", idx, exc)
                        continue

                return listings
            except FacebookAuthError:
                raise
            except Exception as exc:
                logger.warning("Error fetching Marketplace listings: %s", exc)
                return []
            finally:
                if page is not None and response_handler is not None:
                    remove_fn = getattr(page, "remove_listener", None)
                    if callable(remove_fn):
                        try:
                            remove_fn("response", response_handler)
                        except Exception:
                            pass
                if gql_tasks:
                    await asyncio.gather(*gql_tasks, return_exceptions=True)

    async def close(self) -> None:
        """Close the Playwright browser context and stop Playwright."""
        async with self._lock:
            await self._close_unlocked()
