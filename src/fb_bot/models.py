"""Shared data models for FB-Marketplace-Bot."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field


class ListingCondition(str, Enum):
    """Facebook Marketplace item condition values."""

    NEW = "New"
    USED_LIKE_NEW = "Used - Like New"
    USED_GOOD = "Used - Good"
    USED_FAIR = "Used - Fair"


class ResponderMode(str, Enum):
    """Phase 2 Messenger auto-responder operating modes."""

    SEMI_AUTO = "semi_auto"
    APPROVAL = "approval"
    DRY_RUN = "dry_run"


class ListingDraft(BaseModel):
    """Draft listing produced by VisionPricingService and edited via Telegram."""

    title: str
    price: int
    currency: str = "AUD"
    category: str
    condition: str
    description: str
    location: str
    photo_paths: list[str] = Field(default_factory=list)
    user_notes: str = ""
    used_web_search: bool = False
    pricing_notes: str = ""
    estimated_market_price: int | None = None


class PublishResult(BaseModel):
    """Outcome of publishing a ListingDraft to Facebook Marketplace."""

    success: bool
    listing_url: str | None = None
    error: str | None = None
    screenshot_path: str | None = None


class ListingRecord(BaseModel):
    """Persisted listing row from SQLite."""

    id: int
    title: str
    price: int
    currency: str
    category: str
    condition: str
    description: str
    location: str
    photo_paths: list[str]
    listing_url: str | None = None
    status: str
    created_at: str
    sold_at: str | None = None


class IncomingMessage(BaseModel):
    """Inbound Facebook Marketplace / Messenger buyer message."""

    thread_id: str
    buyer_name: str
    listing_title: str
    message_text: str
    message_id: str | None = None
    received_at: str | None = None


class ReplyClassification(BaseModel):
    """Intent classification and drafted reply for an inbound buyer message."""

    intent: str
    is_simple_availability: bool
    suggested_reply: str
    confidence: float = 0.0


class PendingReplyRecord(BaseModel):
    """Persisted pending reply awaiting owner approval in Telegram."""

    id: int
    thread_id: str
    buyer_name: str
    listing_id: int | None
    listing_title: str
    buyer_message: str
    suggested_reply: str
    status: str
    created_at: str


class ScrapedListing(BaseModel):
    """Scraped Facebook Marketplace listing details for deal evaluation."""

    url: str
    title: str = ""
    asking_price: int | None = None
    price_text: str = ""
    condition: str = ""
    location: str = ""
    description: str = ""
    seller_name: str = ""
    image_urls: list[str] = Field(default_factory=list)
    error: str | None = None


class DealAnalysis(BaseModel):
    """Market comparison and bargaining recommendation for a Marketplace listing."""

    url: str
    item_name: str
    asking_price: int | None = None
    currency: str = "AUD"
    verdict: str = "Uncertain"
    original_retail_price: str = "Unknown"
    used_market_range: str = "Unknown"
    suggested_offer: int | None = None
    suggested_offer_note: str = ""
    bargain_message: str = ""
    reasoning: str = ""
    cool_features: list[str] = Field(default_factory=list)
    cheaper_sources: list[dict[str, str]] = Field(default_factory=list)
    used_web_search: bool = True
    sources: list[str] = Field(default_factory=list)
