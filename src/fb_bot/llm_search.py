"""Local vision LLM + conditional web search pricing service."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
from pathlib import Path
from typing import Any

import httpx
from openai import APIStatusError, AsyncOpenAI
from PIL import Image, ImageOps

from fb_bot.config import Settings
from fb_bot.models import (
    DealAnalysis,
    IncomingMessage,
    ListingCondition,
    ListingDraft,
    ListingRecord,
    ReplyClassification,
    ScrapedListing,
)

logger = logging.getLogger(__name__)

MAX_PHOTOS = 10
MAX_IMAGE_DIM = 1024
JPEG_QUALITY = 85

VALID_CONDITIONS = [c.value for c in ListingCondition]

_LISTING_STYLE_GUIDE = """\
Seller Writing Style (STRICTLY match this tone and structure):

1. Titles — clean, direct, human (NO robotic SEO stuffing or ALL CAPS):
   - Everyday / tech: "Xiaomi Smart Band 10", "ThinkPad X270", "Full HD Projector", "Sony WH-CH520 Headphones", "Satechi Keyboard Slim X1 (Bluetooth, Backlit, Multi-Device)"
   - Phones / designer: "iPhone 13 mini 128GB – Good Condition – Unlocked", "Balenciaga Black Leather Stiletto Ankle Boots – EU 39"

2. Descriptions — natural, conversational first-person Australian Marketplace tone (NEVER a robotic 4-bullet template):
   - Opening & reason for selling: Start casually ("Selling my ...", "Switched to ... so putting this one on sale", "Only used 2-3 times...", "Works well, selling to clear some space in the house.", "Upgraded recently so no longer need this."). If the seller's notes don't mention a reason, naturally make up a believable, low-key reason (e.g. clearing space, upgraded, barely used).
   - Honest condition: Natural phrasing ("in good working condition", "minor wear as shown in the photos", "well maintained").
   - Electronics: Include accurate real specs cleanly — either compact inline highlights ("battery holds for ~20 days, sleep tracking, heart rate monitor, works well with iPhone/Android") or a short "More specs as below:" section with "- " bullets for spec-heavy items like laptops/phones.
   - Non-electronics: 2-4 concise, friendly sentences of natural prose (only use a few short "•" bullets for designer/fashion items with size/colour/material details).
   - Closing (ALWAYS required):
     * Mention that both Cash and PayID work (e.g. "Cash or PayID both work.").
     * ALWAYS end on the final line with: "Pick up: <Default location>" using the exact Default location provided.

Few-shot examples inspired by the seller's real listings:

Example 1 (Everyday electronics — compact inline specs):
Title: Xiaomi Smart Band 10
Description:
Switched to an Apple Watch so putting this one on sale. In good working condition with minor wear as shown in the photos. Battery holds for ~20 days, sleep tracking, heart rate monitor, works well with iPhone/Android.

Cash or PayID both work.
Pick up: 123 Example St, Carlton VIC 3053

Example 2 (Household / non-electronics — natural short prose):
Title: Electric Oil Column Heater
Description:
Selling my electric heater, works well and heats up a room quickly. Selling to clear some space in the house. Well maintained and in good working condition.

Cash or PayID both work.
Pick up: 123 Example St, Carlton VIC 3053

Example 3 (Spec-heavy electronics — laptop/phone with "More specs as below:"):
Title: ThinkPad X270
Description:
Selling my ThinkPad X270, upgraded recently so no longer need this. Well maintained and in good working condition, minor wear as shown in the photos.

More specs as below:
- Intel Core i5 7th Gen
- 8GB RAM, 256GB SSD
- 12.5" display, USB-C & HDMI
- Freshly reset and ready to use

Cash or PayID both work.
Pick up: 123 Example St, Carlton VIC 3053

Example 4 (Designer / fashion — concise prose + "•" detail bullets):
Title: Balenciaga Black Leather Stiletto Ankle Boots – EU 39
Description:
Only worn 2-3 times, selling to clear some space in the wardrobe. In great condition with minor wear as shown in the photos.

• Brand: Balenciaga
• Size: EU 39
• Colour: Black
• Material: Genuine leather

Cash or PayID both work.
Pick up: 123 Example St, Carlton VIC 3053
"""

_SYSTEM_PROMPT_VISION = f"""\
You are an expert Australian Facebook Marketplace seller assistant.
Analyze the provided product photo(s) and any user notes to create a listing that strictly matches the seller's personal style.

Return ONLY valid JSON with these exact keys:
{{
  "title": "Clean, direct, human title (max 80 chars, NO SEO stuffing)",
  "estimated_market_price_aud": 150,
  "price_confident": true,
  "search_query": null,
  "is_electronics": false,
  "spec_search_query": null,
  "category": "Facebook Marketplace AU category (e.g. Electronics & computers, Mobile phones, Furniture, Household, Appliances, Bags & luggage, Women's clothing & shoes, Men's clothing & shoes, Jewellery and accessories, Sport and outdoors, Musical Instruments, Tools, Toys and games, Miscellaneous)",
  "condition": "New | Used - Like New | Used - Good | Used - Fair",
  "description": "Natural conversational first-person description matching the seller's style below, mentioning Cash or PayID and ending with 'Pick up: <Default location>'.",
  "pricing_notes": "Brief 1-sentence justification for the estimated AUD secondhand market value."
}}

{_LISTING_STYLE_GUIDE}

Electronics & spec lookup rules:
- Set "is_electronics": true for any electronic item (phone, laptop, tablet, keyboard, mouse, headphones, earbuds, smartwatch/fitness band, projector, monitor, TV, speaker, camera, gaming console, router, electronic appliance, etc.).
- When "is_electronics": true, provide a concise "spec_search_query" (e.g. "Xiaomi Smart Band 10 key specs features" or "ThinkPad X270 specifications") so the system can look up accurate real specs online.
- When "is_electronics": false, set "spec_search_query": null.

Pricing & confidence rules:
- Estimate fair secondhand market price in AUD (do NOT add haggling buffer; the system adds markup automatically).
- Set "price_confident": true ONLY when you clearly recognize the exact item/model and know its typical Australian secondhand value.
- Set "price_confident": false (and provide a specific "search_query" like "<brand> <model> used price Australia AUD") when the item is niche, vintage, high-value, ambiguous, or you are unsure of current AUD market prices.
- If the user explicitly specifies a target price in their notes, respect it and set "price_confident": true.
"""

_SYSTEM_PROMPT_PRICING_REFINEMENT = """\
You are an Australian secondhand market pricing analyst.
Given an item's details and web search snippets, estimate its fair secondhand market price in AUD.
Do NOT add a haggling buffer (the caller applies markup separately).

Return ONLY valid JSON:
{
  "estimated_market_price_aud": 220,
  "pricing_notes": "1-sentence summary referencing the market comps found."
}
"""

_SYSTEM_PROMPT_SEARCH_REFINEMENT = f"""\
You are an Australian Facebook Marketplace seller assistant refining a listing draft using verified web search snippets.
Update the description to weave in accurate real product specs from the spec snippets while strictly matching the seller's personal style.
If market pricing snippets are also provided, estimate the fair secondhand market price in AUD (do NOT add a haggling buffer; the caller applies markup separately).

{_LISTING_STYLE_GUIDE}

Return ONLY valid JSON with these exact keys:
{{
  "description": "Refined description in the seller's natural style with accurate specs, mentioning Cash or PayID and ending with 'Pick up: <Default location>'.",
  "estimated_market_price_aud": 220,
  "pricing_notes": "1-sentence summary referencing the market comps found (or empty string if pricing snippets were not provided)."
}}
"""

_SYSTEM_PROMPT_REFINE_DRAFT = f"""\
You are an Australian Facebook Marketplace listing editor.
Update the given listing draft according to the user's instruction while strictly preserving the seller's natural conversational style, Cash/PayID mention, and final 'Pick up: <location>' line.

{_LISTING_STYLE_GUIDE}

Return ONLY valid JSON with these exact keys:
{{
  "title": "...",
  "price": 165,
  "category": "...",
  "condition": "New | Used - Like New | Used - Good | Used - Fair",
  "description": "...",
  "location": "...",
  "pricing_notes": "..."
}}
"""

_SYSTEM_PROMPT_CLASSIFY_REPLY = """\
You are an Australian Facebook Marketplace seller assistant drafting replies to buyer messages.
Classify the buyer's message and write a concise, friendly, natural reply (1-3 short sentences).

Return ONLY valid JSON:
{
  "intent": "availability | offer | question | pickup | other",
  "is_simple_availability": false,
  "suggested_reply": "Concise, polite reply ready to send on Messenger.",
  "confidence": 0.85
}

Rules:
- Set "is_simple_availability": true ONLY if the buyer is solely asking whether the item is still available with no price offer, no delivery request, and no detailed question.
- For price offers ("offer"): remember the listed price includes a small (~10%) haggling buffer. Be polite; counter reasonably on lowballs, or express openness to reasonable offers near the asking price.
- Never promise delivery unless stated in the listing; default to local pickup.
- Keep replies short, natural, and Australian-friendly (no corporate fluff).
"""

_SYSTEM_PROMPT_DEAL_ANALYSIS = """\
You are an expert Australian secondhand market analyst and buyer's advocate for Facebook Marketplace.
Evaluate whether a scraped Facebook Marketplace listing is a good deal using the listing details and Australian retail (RRP) + secondhand market search snippets.

Return ONLY valid JSON with these exact keys:
{
  "item_name": "Clean canonical product name (brand + model + key spec)",
  "verdict": "Great Deal | Fair Deal | Overpriced | Uncertain",
  "original_retail_price": "$499 AUD (or range like $450-$520 AUD, or Unknown)",
  "used_market_range": "$260–$320 AUD (or Unknown)",
  "suggested_offer": 250,
  "reasoning": "- Crisp bullet 1 comparing asking price to RRP and used market\n- Crisp bullet 2 noting condition/value or negotiation angle",
  "cool_features": ["Standout feature 1", "Standout feature 2"],
  "cheaper_sources": [
    {"title": "Store or listing name", "url": "exact URL copied from search snippets", "price": "$220 AUD"}
  ]
}

Rules:
- verdict MUST be one of: "Great Deal", "Fair Deal", "Overpriced", "Uncertain".
- Use "Great Deal" when asking price is clearly below typical AU secondhand market prices for the condition.
- Use "Fair Deal" when asking price is roughly in line with typical AU secondhand market prices.
- Use "Overpriced" when asking price is above typical AU secondhand market prices (or too close to retail RRP for a used item).
- Use "Uncertain" if there is insufficient pricing info or the item is too ambiguous.
- original_retail_price: give the clean AU retail price (e.g. "$250 AUD") without adding discount percentages (the caller computes discount % automatically).
- suggested_offer must be a positive integer AUD amount to offer when bargaining, or null if the item is Free ($0) or Uncertain with no basis.
- Even on a Fair Deal or Great Deal, you may suggest a polite slightly lower or near-asking offer if appropriate; on Overpriced items, suggest a realistic lower offer aligned with the used market range.
- reasoning: keep it SHORT and to the point — max 2-3 brief '- ' bullets, no wordy paragraphs.
- cool_features: optionally list up to 3-4 genuinely notable or cool features of the item (standout specs, capabilities, or design). Return [] if it is an ordinary/basic item with nothing standout.
- cheaper_sources: list any real search results from the snippets below where this same or directly comparable item is found CHEAPER than the asking price (lower-priced AU retailers or secondhand listings). EVERY "url" MUST be copied verbatim from the provided search snippets — NEVER invent, guess, or modify a URL. Return [] if no cheaper source appears in the snippets.
"""

_VALID_DEAL_VERDICTS = {
    "great deal": "Great Deal",
    "fair deal": "Fair Deal",
    "overpriced": "Overpriced",
    "uncertain": "Uncertain",
}

_SIMPLE_AVAILABILITY_PHRASES = {
    "available",
    "still available",
    "is this available",
    "is it available",
    "is this still available",
    "is it still available",
    "hi is this available",
    "hi is this still available",
    "hi is it still available",
    "hello is this available",
    "hello is this still available",
    "hey is this available",
    "hey is this still available",
    "hi there is this still available",
    "still for sale",
    "is this still for sale",
    "is it still for sale",
    "hi is this still for sale",
}

_NON_SIMPLE_TOKENS = re.compile(
    r"(\$|aud|\d+|offer|lowest|best price|negotiable|negotiate|swap|trade|"
    r"deliver|delivery|post|postage|ship|shipping|where|address|suburb|"
    r"when|today|tomorrow|weekend|tonight|pick\s*up|pickup|size|dimension|"
    r"condition|work|working|broken|scratch|receipt|warranty|box|colour|color)",
    flags=re.IGNORECASE,
)


def _is_clear_simple_availability(message_text: str) -> bool:
    """Fast deterministic check for pure 'is this still available?' inquiries."""
    if not message_text or not message_text.strip():
        return False
    if _NON_SIMPLE_TOKENS.search(message_text):
        return False
    normalized = re.sub(r"[^a-z0-9\s]", " ", message_text.lower())
    normalized = re.sub(r"\s+", " ", normalized).strip()
    if normalized in _SIMPLE_AVAILABILITY_PHRASES:
        return True
    if len(normalized) <= 55 and re.fullmatch(
        r"(hi|hello|hey|gday)?\s*(there|mate)?\s*(is\s+)?(this|it|the\s+item)?\s*(still\s+)?(available|for\s+sale)(\s+please)?",
        normalized,
    ):
        return True
    return False


def apply_markup(estimated_market_price: int | float, markup_pct: float) -> int:
    """Apply haggling markup and round cleanly to nearest $5 AUD when >= $20."""
    if estimated_market_price <= 0:
        return 0
    raw = float(estimated_market_price) * (1.0 + float(markup_pct) / 100.0)
    if raw >= 20.0:
        return int(round(raw / 5.0) * 5)
    return max(1, int(round(raw)))


def normalize_condition(raw_condition: str | None) -> str:
    """Map LLM condition output to one of the four Facebook Marketplace condition values."""
    if not raw_condition:
        return ListingCondition.USED_GOOD.value
    cleaned = raw_condition.strip().lower()
    for valid in VALID_CONDITIONS:
        if cleaned == valid.lower():
            return valid
    if "like new" in cleaned or "mint" in cleaned or "excellent" in cleaned:
        return ListingCondition.USED_LIKE_NEW.value
    if "fair" in cleaned or "worn" in cleaned or "poor" in cleaned:
        return ListingCondition.USED_FAIR.value
    if cleaned == "new" or "brand new" in cleaned or "sealed" in cleaned:
        return ListingCondition.NEW.value
    return ListingCondition.USED_GOOD.value


def encode_photo_to_data_url(
    photo_path: str | Path,
    max_dim: int = MAX_IMAGE_DIM,
    quality: int = JPEG_QUALITY,
) -> str:
    """Load, EXIF-orient, resize, and JPEG-encode a photo as a base64 data URL."""
    with Image.open(photo_path) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse JSON from LLM output, tolerating <think> blocks and markdown code fences."""
    text = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL).strip()

    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if fence_match:
        text = fence_match.group(1).strip()

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        parsed = json.loads(text[start : end + 1])
        if isinstance(parsed, dict):
            return parsed

    raise ValueError(f"Could not parse JSON object from LLM response: {raw_text[:200]!r}")


def _to_positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        val = int(round(value))
        return val if val > 0 else None
    if isinstance(value, str):
        digits = re.sub(r"[^\d.]", "", value)
        if not digits:
            return None
        try:
            val = int(round(float(digits)))
            return val if val > 0 else None
        except ValueError:
            return None
    return None


def _normalize_verdict(raw_verdict: Any) -> str:
    """Normalize LLM deal verdict to one of the four canonical values."""
    if not raw_verdict:
        return "Uncertain"
    cleaned = str(raw_verdict).strip().lower()
    if cleaned in _VALID_DEAL_VERDICTS:
        return _VALID_DEAL_VERDICTS[cleaned]
    if "great" in cleaned or "good" in cleaned or "bargain" in cleaned or "steal" in cleaned:
        return "Great Deal"
    if "fair" in cleaned or "reasonable" in cleaned or "average" in cleaned:
        return "Fair Deal"
    if "over" in cleaned or "expensive" in cleaned or "high" in cleaned or "bad" in cleaned:
        return "Overpriced"
    return "Uncertain"


def _format_reasoning(raw_reasoning: Any, max_bullets: int = 3) -> str:
    """Normalize reasoning from string or list of bullets into concise '- ' lines (max 3)."""
    lines: list[str] = []
    if isinstance(raw_reasoning, list):
        for item in raw_reasoning:
            text = str(item).strip().lstrip("-•*").strip()
            if text:
                lines.append(f"- {text}")
    else:
        for part in str(raw_reasoning or "").splitlines():
            text = part.strip().lstrip("-•*").strip()
            if text:
                lines.append(f"- {text}")
    return "\n".join(lines[:max_bullets])


def _format_cool_features(raw_features: Any, max_items: int = 4) -> list[str]:
    """Normalize optional notable/cool features into a clean, deduplicated list."""
    if not isinstance(raw_features, list):
        return []
    features: list[str] = []
    seen: set[str] = set()
    for item in raw_features:
        text = str(item or "").strip().lstrip("-•*").strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        features.append(text[:120])
        if len(features) >= max_items:
            break
    return features


def _validate_cheaper_sources(
    raw_sources: Any,
    valid_snippets_by_url: dict[str, dict[str, str]],
    max_items: int = 5,
) -> list[dict[str, str]]:
    """Strictly validate LLM-returned cheaper_sources against real web search URLs."""
    if not isinstance(raw_sources, list) or not valid_snippets_by_url:
        return []
    validated: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for item in raw_sources:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url or url in seen_urls:
            continue
        if not url.startswith(("http://", "https://")):
            continue
        if url not in valid_snippets_by_url:
            logger.debug("Filtered hallucinated/unverified cheaper_source URL: %r", url)
            continue
        seen_urls.add(url)
        snippet_meta = valid_snippets_by_url[url]
        title = (
            str(item.get("title") or "").strip()
            or str(snippet_meta.get("title") or "").strip()
            or url
        )
        price = str(item.get("price") or "").strip()
        validated.append(
            {
                "title": title[:100],
                "url": url,
                "price": price[:40],
            }
        )
        if len(validated) >= max_items:
            break
    return validated


_PICKUP_LINE_RE = re.compile(
    r"^\s*(?:[-•*]\s*)?pick\s*-?\s*up(?:\s*:|\s+(?:at|from|in)\b|\s+\S).*$",
    flags=re.IGNORECASE,
)
_INLINE_PICKUP_COLON_RE = re.compile(
    r"(?:^|\s+)(?:[-•*]\s*)?pick\s*-?\s*up\s*:.*$",
    flags=re.IGNORECASE,
)
_INLINE_PICKUP_SENTENCE_RE = re.compile(
    r"(?<=[.!?;])\s+pick\s*-?\s*up(?:\s+(?:at|from|in))?\s+.*$",
    flags=re.IGNORECASE,
)
_CASH_RE = re.compile(r"\bcash\b", flags=re.IGNORECASE)
_PAYID_RE = re.compile(r"\bpay\s*id\b", flags=re.IGNORECASE)


def _strip_pickup_segments(text: str) -> list[str]:
    """Strip standalone or inline 'Pick up: ...' / 'Pickup ...' address segments."""
    cleaned_lines: list[str] = []
    for raw_line in text.splitlines():
        if _PICKUP_LINE_RE.match(raw_line):
            continue
        line = _INLINE_PICKUP_COLON_RE.sub("", raw_line)
        line = _INLINE_PICKUP_SENTENCE_RE.sub("", line)
        line = line.rstrip()
        if not line.strip() and raw_line.strip():
            continue
        cleaned_lines.append(line)
    while cleaned_lines and not cleaned_lines[-1].strip():
        cleaned_lines.pop()
    return cleaned_lines


def sync_pickup_location(description: str, location: str) -> str:
    """Update or append the trailing 'Pick up: <location>' line in a description."""
    loc = (location or "").strip()
    if not loc:
        return (description or "").strip()

    pickup_line = f"Pick up: {loc}"
    text = (description or "").strip()
    if not text:
        return pickup_line

    non_pickup_lines = _strip_pickup_segments(text)
    if not non_pickup_lines:
        return pickup_line

    body = "\n".join(non_pickup_lines)
    last_line = non_pickup_lines[-1]
    if _CASH_RE.search(last_line) or _PAYID_RE.search(last_line):
        return f"{body}\n{pickup_line}"
    return f"{body}\n\n{pickup_line}"


def _ensure_listing_footer(description: str, location: str) -> str:
    """Ensure the description mentions Cash/PayID and ends with 'Pick up: <location>'."""
    text = (description or "").strip()
    loc = (location or "").strip()

    lines = _strip_pickup_segments(text)
    body = "\n".join(lines).strip()

    has_cash = bool(_CASH_RE.search(body))
    has_payid = bool(_PAYID_RE.search(body))
    if not (has_cash and has_payid):
        payment_line = "Cash or PayID both work."
        body = f"{body}\n\n{payment_line}" if body else payment_line

    if not loc:
        return body

    pickup_line = f"Pick up: {loc}"
    if not body:
        return pickup_line
    return f"{body}\n{pickup_line}"


def _build_deal_search_subject(listing: ScrapedListing) -> str:
    """Build a clean search subject from listing title and key description fallback."""
    title = re.sub(r"\s+", " ", (listing.title or "").strip())
    if title:
        return title[:100]
    desc_first_line = (listing.description or "").strip().splitlines()
    if desc_first_line:
        return re.sub(r"\s+", " ", desc_first_line[0].strip())[:100]
    return ""


class VisionPricingService:
    """Generates and refines Facebook Marketplace drafts using Ollama + conditional web search."""

    def __init__(self, settings: Settings, client: AsyncOpenAI | None = None) -> None:
        self.settings = settings
        self.client = client or AsyncOpenAI(
            base_url=settings.ollama_base_url,
            api_key="ollama",
        )

    async def _chat_json(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        """Call Ollama's OpenAI-compatible chat completions API and parse JSON."""
        request_kwargs: dict[str, Any] = {
            "model": self.settings.ollama_model,
            "messages": messages,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }
        try:
            response = await self.client.chat.completions.create(
                **request_kwargs,
                extra_body={"think": False},
            )
        except (TypeError, APIStatusError) as exc:
            logger.debug(
                "Chat completion rejected extra_body={'think': False} (%s); retrying without extra_body",
                exc,
            )
            response = await self.client.chat.completions.create(**request_kwargs)
        content = response.choices[0].message.content or ""
        return _extract_json_object(content)

    async def _search_duckduckgo(self, query: str, max_results: int = 5) -> list[dict[str, str]]:
        def _run() -> list[dict[str, str]]:
            try:
                from ddgs import DDGS
            except ImportError:
                from duckduckgo_search import DDGS  # type: ignore[no-redef]

            last_exc: Exception | None = None
            for attempt in range(2):
                results: list[dict[str, str]] = []
                try:
                    with DDGS() as ddgs:
                        for item in ddgs.text(query, max_results=max_results) or []:
                            results.append(
                                {
                                    "title": str(item.get("title", "")),
                                    "snippet": str(item.get("body", item.get("snippet", ""))),
                                    "url": str(item.get("href", item.get("url", ""))),
                                }
                            )
                    if results:
                        return results
                except Exception as exc:
                    last_exc = exc
                    if attempt == 0:
                        logger.debug(
                            "DuckDuckGo search attempt 1 failed for %r (%s); retrying once",
                            query,
                            exc,
                        )
            if last_exc is not None:
                raise last_exc
            return []

        return await asyncio.to_thread(_run)

    async def _search_tavily(self, query: str, max_results: int = 5) -> list[dict[str, str]]:
        if not self.settings.tavily_api_key:
            logger.warning("Tavily search selected but TAVILY_API_KEY is not set; skipping search.")
            return []
        async with httpx.AsyncClient(timeout=15.0) as http:
            resp = await http.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": self.settings.tavily_api_key,
                    "query": query,
                    "max_results": max_results,
                    "search_depth": "basic",
                },
            )
            resp.raise_for_status()
            data = resp.json()
        return [
            {
                "title": str(item.get("title", "")),
                "snippet": str(item.get("content", "")),
                "url": str(item.get("url", "")),
            }
            for item in data.get("results", [])
        ]

    async def _search_brave(self, query: str, max_results: int = 5) -> list[dict[str, str]]:
        if not self.settings.brave_api_key:
            logger.warning("Brave search selected but BRAVE_API_KEY is not set; skipping search.")
            return []
        async with httpx.AsyncClient(timeout=15.0) as http:
            resp = await http.get(
                "https://api.search.brave.com/res/v1/web/search",
                params={"q": query, "count": max_results},
                headers={
                    "Accept": "application/json",
                    "X-Subscription-Token": self.settings.brave_api_key,
                },
            )
            resp.raise_for_status()
            data = resp.json()
        web_results = data.get("web", {}).get("results", [])
        return [
            {
                "title": str(item.get("title", "")),
                "snippet": str(item.get("description", "")),
                "url": str(item.get("url", "")),
            }
            for item in web_results
        ]

    async def _web_search(self, query: str, max_results: int = 5) -> list[dict[str, str]]:
        """Execute conditional web search using the configured provider."""
        provider = self.settings.search_provider
        try:
            if provider == "tavily":
                return await self._search_tavily(query, max_results=max_results)
            if provider == "brave":
                return await self._search_brave(query, max_results=max_results)
            return await self._search_duckduckgo(query, max_results=max_results)
        except Exception as exc:
            logger.warning("Web search (%s) failed for query %r: %s", provider, query, exc)
            return []

    async def _refine_price_with_search(
        self,
        title: str,
        condition: str,
        user_notes: str,
        snippets: list[dict[str, str]],
    ) -> tuple[int | None, str]:
        formatted_snippets = "\n".join(
            f"- {s.get('title', '')}: {s.get('snippet', '')}" for s in snippets
        )
        prompt = (
            f"Item: {title}\n"
            f"Condition: {condition}\n"
            f"Seller notes: {user_notes or 'None'}\n"
            f"Currency: {self.settings.currency}\n\n"
            f"Web search snippets:\n{formatted_snippets}"
        )
        data = await self._chat_json(
            [
                {"role": "system", "content": _SYSTEM_PROMPT_PRICING_REFINEMENT},
                {"role": "user", "content": prompt},
            ]
        )
        refined_price = _to_positive_int(data.get("estimated_market_price_aud"))
        pricing_notes = str(data.get("pricing_notes", "")).strip()
        return refined_price, pricing_notes

    async def _refine_with_search(
        self,
        *,
        title: str,
        condition: str,
        category: str,
        description: str,
        user_notes: str,
        location: str,
        price_snippets: list[dict[str, str]],
        spec_snippets: list[dict[str, str]],
    ) -> tuple[int | None, str, str]:
        """Single follow-up LLM call combining pricing comps and/or electronics spec snippets."""
        if price_snippets and not spec_snippets:
            refined_price, pricing_notes = await self._refine_price_with_search(
                title=title,
                condition=condition,
                user_notes=user_notes,
                snippets=price_snippets,
            )
            return refined_price, pricing_notes, ""

        def _fmt(items: list[dict[str, str]]) -> str:
            return "\n".join(
                f"- {s.get('title', '')}: {s.get('snippet', '')}" for s in items
            )

        prompt_parts = [
            f"Item: {title}",
            f"Category: {category}",
            f"Condition: {condition}",
            f"Default location: {location}",
            f"Seller notes: {user_notes or 'None'}",
            f"Currency: {self.settings.currency}",
            "",
            f"Current draft description:\n{description or 'None'}",
            "",
            f"Verified product spec search snippets:\n{_fmt(spec_snippets)}",
        ]
        if price_snippets:
            prompt_parts.extend(
                [
                    "",
                    f"Australian secondhand market pricing snippets:\n{_fmt(price_snippets)}",
                ]
            )
        else:
            prompt_parts.append(
                "\nNote: Pricing snippets were not needed; only refine the description with accurate specs."
            )

        data = await self._chat_json(
            [
                {"role": "system", "content": _SYSTEM_PROMPT_SEARCH_REFINEMENT},
                {"role": "user", "content": "\n".join(prompt_parts)},
            ]
        )
        refined_price = _to_positive_int(data.get("estimated_market_price_aud"))
        pricing_notes = str(data.get("pricing_notes", "")).strip()
        refined_description = str(data.get("description", "")).strip()
        return refined_price, pricing_notes, refined_description

    async def generate_draft(
        self,
        photo_paths: list[str],
        user_notes: str = "",
    ) -> ListingDraft:
        """Analyze up to 10 photos with local vision LLM + conditional web search pricing & specs."""
        selected_photos = list(photo_paths)[:MAX_PHOTOS]
        if not selected_photos:
            raise ValueError("At least one photo path is required to generate a listing draft")

        data_urls = await asyncio.to_thread(
            lambda: [encode_photo_to_data_url(p) for p in selected_photos]
        )

        user_content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    f"Currency: {self.settings.currency}\n"
                    f"Default location: {self.settings.default_location}\n"
                    f"User notes: {user_notes.strip() if user_notes else 'None'}\n"
                    "Inspect the photo(s) and return the listing JSON."
                ),
            }
        ]
        for url in data_urls:
            user_content.append({"type": "image_url", "image_url": {"url": url}})

        initial = await self._chat_json(
            [
                {"role": "system", "content": _SYSTEM_PROMPT_VISION},
                {"role": "user", "content": user_content},
            ]
        )

        title = str(initial.get("title", "Untitled Item")).strip()[:100]
        category = str(initial.get("category", "Miscellaneous")).strip() or "Miscellaneous"
        condition = normalize_condition(initial.get("condition"))
        description = str(initial.get("description", "")).strip()
        pricing_notes = str(initial.get("pricing_notes", "")).strip()

        estimated_market_price = _to_positive_int(initial.get("estimated_market_price_aud"))
        price_confident = bool(initial.get("price_confident", False))
        search_query = initial.get("search_query")
        is_electronics = bool(initial.get("is_electronics", False))
        spec_search_query = initial.get("spec_search_query")

        needs_price_search = (not price_confident) or (estimated_market_price is None)
        needs_spec_search = is_electronics

        price_snippets: list[dict[str, str]] = []
        spec_snippets: list[dict[str, str]] = []

        if needs_price_search and needs_spec_search:
            price_query = (
                str(search_query).strip()
                if isinstance(search_query, str) and search_query.strip()
                else f"{title} used price Australia {self.settings.currency}"
            )
            spec_query = (
                str(spec_search_query).strip()
                if isinstance(spec_search_query, str) and spec_search_query.strip()
                else f"{title} key specs features"
            )
            price_snippets, spec_snippets = await asyncio.gather(
                self._web_search(price_query),
                self._web_search(spec_query),
            )
        elif needs_price_search:
            price_query = (
                str(search_query).strip()
                if isinstance(search_query, str) and search_query.strip()
                else f"{title} used price Australia {self.settings.currency}"
            )
            price_snippets = await self._web_search(price_query)
        elif needs_spec_search:
            spec_query = (
                str(spec_search_query).strip()
                if isinstance(spec_search_query, str) and spec_search_query.strip()
                else f"{title} key specs features"
            )
            spec_snippets = await self._web_search(spec_query)

        used_web_search = False
        if price_snippets or spec_snippets:
            used_web_search = True
            refined_price, refined_notes, refined_description = await self._refine_with_search(
                title=title,
                condition=condition,
                category=category,
                description=description,
                user_notes=user_notes,
                location=self.settings.default_location,
                price_snippets=price_snippets,
                spec_snippets=spec_snippets,
            )
            if price_snippets:
                if refined_price is not None:
                    estimated_market_price = refined_price
                if refined_notes:
                    pricing_notes = refined_notes
            if spec_snippets and refined_description:
                description = refined_description

        description = _ensure_listing_footer(description, self.settings.default_location)

        listing_price = (
            apply_markup(estimated_market_price, self.settings.price_markup_pct)
            if estimated_market_price is not None
            else 0
        )

        return ListingDraft(
            title=title,
            price=listing_price,
            currency=self.settings.currency,
            category=category,
            condition=condition,
            description=description,
            location=self.settings.default_location,
            photo_paths=selected_photos,
            user_notes=user_notes,
            used_web_search=used_web_search,
            pricing_notes=pricing_notes,
            estimated_market_price=estimated_market_price,
        )

    async def refine_draft(self, draft: ListingDraft, instruction: str) -> ListingDraft:
        """Apply a natural-language user edit instruction to an existing ListingDraft."""
        current_payload = {
            "title": draft.title,
            "price": draft.price,
            "currency": draft.currency,
            "category": draft.category,
            "condition": draft.condition,
            "description": draft.description,
            "location": draft.location,
            "pricing_notes": draft.pricing_notes,
        }
        updated = await self._chat_json(
            [
                {"role": "system", "content": _SYSTEM_PROMPT_REFINE_DRAFT},
                {
                    "role": "user",
                    "content": (
                        f"Current draft JSON:\n{json.dumps(current_payload, indent=2)}\n\n"
                        f"User instruction: {instruction.strip()}"
                    ),
                },
            ]
        )

        new_price = _to_positive_int(updated.get("price"))
        new_location = str(updated.get("location", draft.location)).strip() or draft.location
        new_description = _ensure_listing_footer(
            str(updated.get("description", draft.description)).strip(),
            new_location,
        )
        return ListingDraft(
            title=str(updated.get("title", draft.title)).strip()[:100] or draft.title,
            price=new_price if new_price is not None else draft.price,
            currency=draft.currency,
            category=str(updated.get("category", draft.category)).strip() or draft.category,
            condition=normalize_condition(updated.get("condition", draft.condition)),
            description=new_description,
            location=new_location,
            photo_paths=list(draft.photo_paths),
            user_notes=draft.user_notes,
            used_web_search=draft.used_web_search,
            pricing_notes=str(updated.get("pricing_notes", draft.pricing_notes)).strip(),
            estimated_market_price=draft.estimated_market_price,
        )

    async def classify_and_draft_reply(
        self,
        incoming: IncomingMessage,
        listing: ListingRecord | None = None,
    ) -> ReplyClassification:
        """Classify an inbound buyer message and draft a concise reply.

        Uses fast deterministic detection for simple availability checks so they
        never require an LLM round-trip.
        """
        location = listing.location if listing is not None else self.settings.default_location
        if _is_clear_simple_availability(incoming.message_text):
            first_name = (incoming.buyer_name or "").strip().split(" ")[0]
            greeting = f"Hi {first_name}," if first_name else "Hi!"
            reply = (
                f"{greeting} yes it's still available! "
                f"Pickup is from {location}. Let me know if you'd like to arrange a time."
            )
            return ReplyClassification(
                intent="availability",
                is_simple_availability=True,
                suggested_reply=reply,
                confidence=0.98,
            )

        listing_context = (
            f"Listing title: {listing.title}\n"
            f"Listed price: ${listing.price} {listing.currency}\n"
            f"Condition: {listing.condition}\n"
            f"Pickup location: {listing.location}\n"
            f"Description:\n{listing.description}\n"
            if listing is not None
            else f"Listing title: {incoming.listing_title}\nPickup location: {location}\n"
        )
        prompt = (
            f"{listing_context}\n"
            f"Buyer name: {incoming.buyer_name}\n"
            f"Buyer message: {incoming.message_text}\n"
            "Classify the intent and draft a concise reply."
        )
        data = await self._chat_json(
            [
                {"role": "system", "content": _SYSTEM_PROMPT_CLASSIFY_REPLY},
                {"role": "user", "content": prompt},
            ]
        )

        valid_intents = {"availability", "offer", "question", "pickup", "other"}
        raw_intent = str(data.get("intent", "other")).strip().lower()
        intent = raw_intent if raw_intent in valid_intents else "other"
        is_simple = bool(data.get("is_simple_availability", False)) and intent == "availability"

        suggested_reply = str(data.get("suggested_reply", "")).strip()
        if not suggested_reply:
            suggested_reply = (
                f"Thanks for reaching out! Pickup is from {location} — let me know what works for you."
            )

        try:
            confidence = float(data.get("confidence", 0.75))
        except (TypeError, ValueError):
            confidence = 0.75
        confidence = max(0.0, min(1.0, confidence))

        return ReplyClassification(
            intent=intent,
            is_simple_availability=is_simple,
            suggested_reply=suggested_reply,
            confidence=confidence,
        )

    async def evaluate_marketplace_deal(self, listing: ScrapedListing) -> DealAnalysis:
        """Evaluate a scraped FB Marketplace listing against AU retail & secondhand prices."""
        currency = self.settings.currency
        subject = _build_deal_search_subject(listing)

        retail_snippets: list[dict[str, str]] = []
        used_snippets: list[dict[str, str]] = []
        if subject:
            retail_query = f"{subject} Australia retail price RRP {currency}"
            used_query = f"{subject} used secondhand price Australia eBay Gumtree"
            retail_snippets, used_snippets = await asyncio.gather(
                self._web_search(retail_query, max_results=5),
                self._web_search(used_query, max_results=5),
            )

        used_web_search = bool(retail_snippets or used_snippets)
        sources: list[str] = []
        valid_snippets_by_url: dict[str, dict[str, str]] = {}
        for snippet in (*retail_snippets, *used_snippets):
            url = str(snippet.get("url", "")).strip()
            if url and url not in valid_snippets_by_url:
                valid_snippets_by_url[url] = snippet
                if len(sources) < 6:
                    sources.append(url)

        def _fmt_snippets(items: list[dict[str, str]]) -> str:
            if not items:
                return "No web search results found."
            formatted: list[str] = []
            for s in items:
                title = str(s.get("title", "")).strip() or "Untitled"
                url = str(s.get("url", "")).strip()
                body = str(s.get("snippet", "")).strip()
                if url:
                    formatted.append(
                        f"- Title: {title}\n  URL: {url}\n  Snippet: {body}"
                    )
                else:
                    formatted.append(f"- Title: {title}\n  Snippet: {body}")
            return "\n".join(formatted)

        asking_str = (
            "Free ($0)"
            if listing.asking_price == 0
            else (
                f"${listing.asking_price} {currency}"
                if listing.asking_price is not None
                else (listing.price_text or "Unknown")
            )
        )
        description_excerpt = (listing.description or "").strip()[:1200] or "None"

        prompt = (
            f"Listing URL: {listing.url}\n"
            f"Listing Title: {listing.title or 'Unknown'}\n"
            f"Asking Price: {asking_str}\n"
            f"Raw Price Text: {listing.price_text or 'N/A'}\n"
            f"Condition: {listing.condition or 'Unknown'}\n"
            f"Location: {listing.location or 'Unknown'}\n"
            f"Seller: {listing.seller_name or 'Unknown'}\n"
            f"Description:\n{description_excerpt}\n\n"
            f"Currency: {currency}\n\n"
            f"Australian Retail / RRP Search Snippets:\n{_fmt_snippets(retail_snippets)}\n\n"
            f"Australian Secondhand / Used Market Search Snippets:\n{_fmt_snippets(used_snippets)}\n\n"
            "Evaluate this deal and return the required JSON."
        )

        fallback_name = listing.title.strip() or "Unknown Item"
        try:
            data = await self._chat_json(
                [
                    {"role": "system", "content": _SYSTEM_PROMPT_DEAL_ANALYSIS},
                    {"role": "user", "content": prompt},
                ]
            )
        except Exception as exc:
            logger.warning("Deal analysis LLM call failed for %s: %s", listing.url, exc)
            return DealAnalysis(
                url=listing.url,
                item_name=fallback_name,
                asking_price=listing.asking_price,
                currency=currency,
                verdict="Uncertain",
                original_retail_price="Unknown",
                used_market_range="Unknown",
                suggested_offer=None,
                suggested_offer_note="",
                bargain_message="",
                reasoning=(
                    "- Automated analysis could not complete cleanly.\n"
                    "- Check comparable sold listings on eBay AU / Gumtree before making an offer."
                ),
                cool_features=[],
                cheaper_sources=[],
                used_web_search=used_web_search,
                sources=sources,
            )

        item_name = str(data.get("item_name") or "").strip() or fallback_name
        verdict = _normalize_verdict(data.get("verdict"))

        original_retail = str(data.get("original_retail_price") or "").strip() or "Unknown"
        used_range = str(data.get("used_market_range") or "").strip() or "Unknown"

        suggested_offer = (
            None
            if listing.asking_price == 0
            else _to_positive_int(data.get("suggested_offer"))
        )
        suggested_offer_note = str(data.get("suggested_offer_note") or "").strip()
        bargain_message = str(data.get("bargain_message") or "").strip()
        reasoning = _format_reasoning(data.get("reasoning"))
        cool_features = _format_cool_features(data.get("cool_features"))
        cheaper_sources = _validate_cheaper_sources(
            data.get("cheaper_sources"), valid_snippets_by_url
        )

        if not reasoning:
            if not used_web_search:
                reasoning = "- Limited AU web pricing data was available; verdict is based on general market knowledge."
            else:
                reasoning = "- Evaluated against available Australian retail and secondhand listings."

        return DealAnalysis(
            url=listing.url,
            item_name=item_name,
            asking_price=listing.asking_price,
            currency=currency,
            verdict=verdict,
            original_retail_price=original_retail,
            used_market_range=used_range,
            suggested_offer=suggested_offer,
            suggested_offer_note=suggested_offer_note,
            bargain_message=bargain_message,
            reasoning=reasoning,
            cool_features=cool_features,
            cheaper_sources=cheaper_sources,
            used_web_search=used_web_search,
            sources=sources,
        )
