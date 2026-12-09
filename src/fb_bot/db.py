"""SQLite persistence layer for FB-Marketplace-Bot (Phase 1 + Phase 2 schema)."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fb_bot.models import ListingDraft, ListingRecord, PendingReplyRecord

_MARKETPLACE_ITEM_URL_RE = re.compile(
    r"https?://(?:www\.|m\.|mobile\.|web\.)?(?:facebook\.com|fb\.com)/marketplace/item/\d+",
    re.IGNORECASE,
)


def _is_marketplace_item_url(url: str | None) -> bool:
    """Return True if *url* points to a numeric Facebook Marketplace item page."""
    if not url or not isinstance(url, str):
        return False
    return bool(_MARKETPLACE_ITEM_URL_RE.search(url.strip()))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _days_since(iso_timestamp: str) -> int:
    try:
        created = datetime.fromisoformat(iso_timestamp)
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        delta = datetime.now(timezone.utc) - created
        return max(0, delta.days)
    except ValueError:
        return 0


class Database:
    """Thin, synchronous SQLite wrapper for listings, settings, and Phase 2 messaging."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
        cols = {
            row["name"]
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def init_db(self) -> None:
        """Create Phase 1 and Phase 2 tables if they do not exist."""
        with self._connect() as conn:
            conn.executescript(
                """
                PRAGMA journal_mode = WAL;

                CREATE TABLE IF NOT EXISTS listings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    price INTEGER NOT NULL,
                    currency TEXT NOT NULL DEFAULT 'AUD',
                    category TEXT NOT NULL,
                    condition TEXT NOT NULL,
                    description TEXT NOT NULL,
                    location TEXT NOT NULL,
                    photo_paths TEXT NOT NULL DEFAULT '[]',
                    listing_url TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL,
                    sold_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_listings_status
                    ON listings (status);

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                -- Phase 2: Messenger buyer tracking and auto-responder
                CREATE TABLE IF NOT EXISTS buyers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    thread_id TEXT UNIQUE,
                    fb_user_id TEXT UNIQUE,
                    name TEXT NOT NULL,
                    thread_url TEXT,
                    listing_id INTEGER,
                    listing_title TEXT NOT NULL DEFAULT '',
                    first_seen_at TEXT NOT NULL,
                    last_message_at TEXT,
                    notes TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY (listing_id) REFERENCES listings(id) ON DELETE SET NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    buyer_id INTEGER NOT NULL,
                    thread_id TEXT NOT NULL DEFAULT '',
                    buyer_name TEXT NOT NULL DEFAULT '',
                    listing_id INTEGER,
                    listing_title TEXT NOT NULL DEFAULT '',
                    direction TEXT NOT NULL,
                    body TEXT NOT NULL,
                    sent_at TEXT NOT NULL,
                    external_id TEXT,
                    FOREIGN KEY (buyer_id) REFERENCES buyers(id) ON DELETE CASCADE,
                    FOREIGN KEY (listing_id) REFERENCES listings(id) ON DELETE SET NULL
                );

                CREATE INDEX IF NOT EXISTS idx_messages_buyer_id
                    ON messages (buyer_id);

                CREATE INDEX IF NOT EXISTS idx_messages_thread_id
                    ON messages (thread_id);

                CREATE INDEX IF NOT EXISTS idx_messages_external_id
                    ON messages (external_id);

                CREATE TABLE IF NOT EXISTS pending_replies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    buyer_id INTEGER NOT NULL,
                    thread_id TEXT NOT NULL DEFAULT '',
                    buyer_name TEXT NOT NULL DEFAULT '',
                    listing_id INTEGER,
                    listing_title TEXT NOT NULL DEFAULT '',
                    incoming_message_id INTEGER,
                    buyer_message TEXT NOT NULL DEFAULT '',
                    draft_reply TEXT NOT NULL,
                    suggested_reply TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    resolved_at TEXT,
                    FOREIGN KEY (buyer_id) REFERENCES buyers(id) ON DELETE CASCADE,
                    FOREIGN KEY (listing_id) REFERENCES listings(id) ON DELETE SET NULL,
                    FOREIGN KEY (incoming_message_id) REFERENCES messages(id) ON DELETE SET NULL
                );

                CREATE INDEX IF NOT EXISTS idx_pending_replies_status
                    ON pending_replies (status);
                """
            )

            # Lightweight schema migrations for existing Phase 1 DB files
            self._ensure_column(conn, "buyers", "thread_id", "TEXT")
            self._ensure_column(conn, "buyers", "listing_title", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "messages", "thread_id", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "messages", "buyer_name", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "messages", "listing_title", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "pending_replies", "thread_id", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "pending_replies", "buyer_name", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "pending_replies", "listing_title", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "pending_replies", "buyer_message", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "pending_replies", "suggested_reply", "TEXT NOT NULL DEFAULT ''")

    @staticmethod
    def _row_to_listing(row: sqlite3.Row) -> ListingRecord:
        try:
            photos = json.loads(row["photo_paths"])
            if not isinstance(photos, list):
                photos = []
        except (TypeError, json.JSONDecodeError):
            photos = []

        return ListingRecord(
            id=int(row["id"]),
            title=str(row["title"]),
            price=int(row["price"]),
            currency=str(row["currency"]),
            category=str(row["category"]),
            condition=str(row["condition"]),
            description=str(row["description"]),
            location=str(row["location"]),
            photo_paths=[str(p) for p in photos],
            listing_url=row["listing_url"],
            status=str(row["status"]),
            created_at=str(row["created_at"]),
            sold_at=row["sold_at"],
        )

    @staticmethod
    def _row_to_pending_reply(row: sqlite3.Row) -> PendingReplyRecord:
        suggested = str(row["suggested_reply"] or row["draft_reply"] or "")
        return PendingReplyRecord(
            id=int(row["id"]),
            thread_id=str(row["thread_id"]),
            buyer_name=str(row["buyer_name"]),
            listing_id=int(row["listing_id"]) if row["listing_id"] is not None else None,
            listing_title=str(row["listing_title"]),
            buyer_message=str(row["buyer_message"]),
            suggested_reply=suggested,
            status=str(row["status"]),
            created_at=str(row["created_at"]),
        )

    # ------------------------------------------------------------------
    # Phase 1: Listings & Settings
    # ------------------------------------------------------------------

    def create_listing(self, draft: ListingDraft, listing_url: str | None = None) -> int:
        """Insert a published listing and return its integer ID."""
        now = _utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO listings (
                    title, price, currency, category, condition,
                    description, location, photo_paths, listing_url,
                    status, created_at, sold_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, NULL)
                """,
                (
                    draft.title,
                    int(draft.price),
                    draft.currency,
                    draft.category,
                    draft.condition,
                    draft.description,
                    draft.location,
                    json.dumps(list(draft.photo_paths)),
                    listing_url,
                    now,
                ),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def get_listing(self, listing_id: int) -> ListingRecord | None:
        """Fetch a single listing by ID, or None if not found."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM listings WHERE id = ?",
                (listing_id,),
            ).fetchone()
        return self._row_to_listing(row) if row is not None else None

    def list_active_listings(self) -> list[ListingRecord]:
        """Return all listings with status='active', newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM listings
                WHERE status = 'active'
                ORDER BY created_at DESC, id DESC
                """
            ).fetchall()
        return [self._row_to_listing(row) for row in rows]

    def sync_fb_listings(self, items: list[dict[str, Any]]) -> tuple[int, int]:
        """Upsert scraped Facebook Marketplace listings into the local SQLite database.

        Matches existing listings by exact ``listing_url`` first, then case-insensitive
        ``title``. Updates ``price`` and ``listing_url`` when changed, or inserts a new
        active row if not found. Returns ``(added, updated)``.
        """
        added = 0
        updated = 0
        now = _utc_now_iso()

        with self._connect() as conn:
            for item in items:
                title = str(item.get("title") or "").strip()
                if not title:
                    continue

                price = int(item.get("price") or 0)
                raw_url = str(item.get("listing_url") or "").strip()
                listing_url = raw_url or None
                currency = str(item.get("currency") or "AUD").strip() or "AUD"
                location = str(item.get("location") or "").strip()
                category = str(item.get("category") or "Other").strip() or "Other"
                condition = str(item.get("condition") or "Used - Good").strip() or "Used - Good"
                description = str(item.get("description") or "").strip()
                raw_listed_at = str(item.get("listed_at") or "").strip()
                listed_at = raw_listed_at or None

                existing = None
                if listing_url:
                    existing = conn.execute(
                        "SELECT id, price, listing_url, created_at FROM listings WHERE listing_url = ? LIMIT 1",
                        (listing_url,),
                    ).fetchone()
                if existing is None:
                    existing = conn.execute(
                        "SELECT id, price, listing_url, created_at FROM listings WHERE LOWER(TRIM(title)) = LOWER(?) LIMIT 1",
                        (title,),
                    ).fetchone()

                if existing is not None:
                    existing_url = existing["listing_url"]
                    if _is_marketplace_item_url(listing_url):
                        new_url = listing_url
                    elif listing_url is not None and not _is_marketplace_item_url(existing_url):
                        new_url = listing_url
                    else:
                        new_url = existing_url
                    new_created_at = listed_at if listed_at is not None else existing["created_at"]
                    if (
                        int(existing["price"]) != price
                        or existing["listing_url"] != new_url
                        or existing["created_at"] != new_created_at
                    ):
                        conn.execute(
                            """
                            UPDATE listings
                            SET price = ?, listing_url = ?, created_at = ?
                            WHERE id = ?
                            """,
                            (price, new_url, new_created_at, existing["id"]),
                        )
                        updated += 1
                else:
                    created_at = listed_at or now
                    conn.execute(
                        """
                        INSERT INTO listings (
                            title, price, currency, category, condition,
                            description, location, photo_paths, listing_url,
                            status, created_at, sold_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, '[]', ?, 'active', ?, NULL)
                        """,
                        (
                            title,
                            price,
                            currency,
                            category,
                            condition,
                            description,
                            location,
                            listing_url,
                            created_at,
                        ),
                    )
                    added += 1

        return added, updated

    def mark_listing_sold(self, listing_id: int) -> bool:
        """Mark a listing as sold and record its sold_at timestamp."""
        now = _utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE listings
                SET status = 'sold', sold_at = COALESCE(sold_at, ?)
                WHERE id = ?
                """,
                (now, listing_id),
            )
            return cur.rowcount > 0

    def update_listing_status(self, listing_id: int, status: str) -> bool:
        """Update a listing's status (sets sold_at when transitioning to 'sold')."""
        now = _utc_now_iso()
        with self._connect() as conn:
            if status == "sold":
                cur = conn.execute(
                    """
                    UPDATE listings
                    SET status = ?, sold_at = COALESCE(sold_at, ?)
                    WHERE id = ?
                    """,
                    (status, now, listing_id),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE listings
                    SET status = ?
                    WHERE id = ?
                    """,
                    (status, listing_id),
                )
            return cur.rowcount > 0

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        """Retrieve a persistent key/value setting."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?",
                (key,),
            ).fetchone()
        return str(row["value"]) if row is not None else default

    def set_setting(self, key: str, value: str) -> None:
        """Upsert a persistent key/value setting."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, now),
            )

    # ------------------------------------------------------------------
    # Phase 2: Buyers, Messages, Pending Replies & Unsold Summary
    # ------------------------------------------------------------------

    def _upsert_buyer_conn(
        self,
        conn: sqlite3.Connection,
        thread_id: str,
        buyer_name: str,
        listing_id: int | None = None,
        listing_title: str = "",
    ) -> int:
        now = _utc_now_iso()
        thread_url = f"https://www.facebook.com/messages/t/{thread_id}"
        existing = conn.execute(
            "SELECT id, listing_id, listing_title FROM buyers WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()

        if existing is not None:
            new_listing_id = listing_id if listing_id is not None else existing["listing_id"]
            new_listing_title = listing_title if listing_title else existing["listing_title"]
            conn.execute(
                """
                UPDATE buyers
                SET name = ?,
                    thread_url = ?,
                    listing_id = ?,
                    listing_title = ?,
                    last_message_at = ?
                WHERE id = ?
                """,
                (
                    buyer_name or "Unknown Buyer",
                    thread_url,
                    new_listing_id,
                    new_listing_title,
                    now,
                    existing["id"],
                ),
            )
            return int(existing["id"])

        cur = conn.execute(
            """
            INSERT INTO buyers (
                thread_id, name, thread_url, listing_id,
                listing_title, first_seen_at, last_message_at, notes
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, '')
            """,
            (
                thread_id,
                buyer_name or "Unknown Buyer",
                thread_url,
                listing_id,
                listing_title,
                now,
                now,
            ),
        )
        assert cur.lastrowid is not None
        return int(cur.lastrowid)

    def upsert_buyer(
        self,
        thread_id: str,
        buyer_name: str,
        listing_id: int | None = None,
        listing_title: str = "",
    ) -> int:
        """Create or update a buyer record keyed by Messenger thread_id."""
        with self._connect() as conn:
            return self._upsert_buyer_conn(
                conn,
                thread_id=thread_id,
                buyer_name=buyer_name,
                listing_id=listing_id,
                listing_title=listing_title,
            )

    def record_message(
        self,
        thread_id: str,
        buyer_name: str,
        direction: str,
        body: str,
        external_id: str | None = None,
        listing_id: int | None = None,
        listing_title: str = "",
    ) -> bool:
        """Idempotently record an inbound/outbound message.

        Returns False if duplicate external_id or identical last inbound message
        for the same thread_id.
        """
        now = _utc_now_iso()
        clean_body = body.strip()
        with self._connect() as conn:
            if external_id:
                dup = conn.execute(
                    "SELECT 1 FROM messages WHERE external_id = ? LIMIT 1",
                    (external_id,),
                ).fetchone()
                if dup is not None:
                    return False

            if direction == "inbound":
                last_inbound = conn.execute(
                    """
                    SELECT body FROM messages
                    WHERE thread_id = ? AND direction = 'inbound'
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (thread_id,),
                ).fetchone()
                if last_inbound is not None and str(last_inbound["body"]).strip() == clean_body:
                    return False

            buyer_id = self._upsert_buyer_conn(
                conn,
                thread_id=thread_id,
                buyer_name=buyer_name,
                listing_id=listing_id,
                listing_title=listing_title,
            )
            conn.execute(
                """
                INSERT INTO messages (
                    buyer_id, thread_id, buyer_name, listing_id,
                    listing_title, direction, body, sent_at, external_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    buyer_id,
                    thread_id,
                    buyer_name or "Unknown Buyer",
                    listing_id,
                    listing_title,
                    direction,
                    clean_body,
                    now,
                    external_id,
                ),
            )
            return True

    def create_pending_reply(
        self,
        thread_id: str,
        buyer_name: str,
        listing_id: int | None,
        listing_title: str,
        buyer_message: str,
        suggested_reply: str,
    ) -> int:
        """Create a pending reply record awaiting owner approval in Telegram."""
        now = _utc_now_iso()
        with self._connect() as conn:
            buyer_id = self._upsert_buyer_conn(
                conn,
                thread_id=thread_id,
                buyer_name=buyer_name,
                listing_id=listing_id,
                listing_title=listing_title,
            )
            cur = conn.execute(
                """
                INSERT INTO pending_replies (
                    buyer_id, thread_id, buyer_name, listing_id, listing_title,
                    buyer_message, draft_reply, suggested_reply, status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    buyer_id,
                    thread_id,
                    buyer_name or "Unknown Buyer",
                    listing_id,
                    listing_title,
                    buyer_message,
                    suggested_reply,
                    suggested_reply,
                    now,
                ),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def get_pending_reply(self, reply_id: int) -> PendingReplyRecord | None:
        """Fetch a pending reply by ID, or None if not found."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pending_replies WHERE id = ?",
                (reply_id,),
            ).fetchone()
        return self._row_to_pending_reply(row) if row is not None else None

    def list_pending_replies(self) -> list[PendingReplyRecord]:
        """List all pending replies with status='pending', oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM pending_replies
                WHERE status = 'pending'
                ORDER BY created_at ASC, id ASC
                """
            ).fetchall()
        return [self._row_to_pending_reply(row) for row in rows]

    def update_pending_reply(
        self,
        reply_id: int,
        status: str,
        suggested_reply: str | None = None,
    ) -> bool:
        """Update a pending reply's status and optionally its suggested_reply text."""
        now = _utc_now_iso()
        resolved_at = now if status != "pending" else None
        with self._connect() as conn:
            if suggested_reply is not None:
                cur = conn.execute(
                    """
                    UPDATE pending_replies
                    SET status = ?,
                        suggested_reply = ?,
                        draft_reply = ?,
                        resolved_at = COALESCE(?, resolved_at)
                    WHERE id = ?
                    """,
                    (status, suggested_reply, suggested_reply, resolved_at, reply_id),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE pending_replies
                    SET status = ?,
                        resolved_at = COALESCE(?, resolved_at)
                    WHERE id = ?
                    """,
                    (status, resolved_at, reply_id),
                )
            return cur.rowcount > 0

    def find_listing_by_title(self, title: str) -> ListingRecord | None:
        """Case-insensitive match against active listings (exact first, then substring)."""
        query = title.strip().lower()
        if not query:
            return None

        active = self.list_active_listings()
        for listing in active:
            if listing.title.strip().lower() == query:
                return listing

        best_match: ListingRecord | None = None
        best_score = 0
        for listing in active:
            cand = listing.title.strip().lower()
            if query in cand or cand in query:
                score = min(len(query), len(cand))
                if score > best_score:
                    best_score = score
                    best_match = listing
        return best_match

    def list_buyers_and_inquiries(self, listing_id: int | None = None) -> list[dict[str, Any]]:
        """Return buyer/inquiry records with message counts and latest message."""
        with self._connect() as conn:
            if listing_id is not None:
                rows = conn.execute(
                    """
                    SELECT
                        b.id AS buyer_id,
                        b.thread_id,
                        b.name AS buyer_name,
                        b.listing_id,
                        COALESCE(NULLIF(b.listing_title, ''), l.title, '') AS listing_title,
                        b.first_seen_at,
                        b.last_message_at,
                        (SELECT COUNT(*) FROM messages m WHERE m.buyer_id = b.id) AS message_count,
                        (SELECT m.body FROM messages m WHERE m.buyer_id = b.id ORDER BY m.id DESC LIMIT 1) AS last_message
                    FROM buyers b
                    LEFT JOIN listings l ON l.id = b.listing_id
                    WHERE b.listing_id = ?
                    ORDER BY b.last_message_at DESC, b.id DESC
                    """,
                    (listing_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT
                        b.id AS buyer_id,
                        b.thread_id,
                        b.name AS buyer_name,
                        b.listing_id,
                        COALESCE(NULLIF(b.listing_title, ''), l.title, '') AS listing_title,
                        b.first_seen_at,
                        b.last_message_at,
                        (SELECT COUNT(*) FROM messages m WHERE m.buyer_id = b.id) AS message_count,
                        (SELECT m.body FROM messages m WHERE m.buyer_id = b.id ORDER BY m.id DESC LIMIT 1) AS last_message
                    FROM buyers b
                    LEFT JOIN listings l ON l.id = b.listing_id
                    ORDER BY b.last_message_at DESC, b.id DESC
                    """
                ).fetchall()

        return [
            {
                "buyer_id": int(row["buyer_id"]),
                "thread_id": str(row["thread_id"] or ""),
                "buyer_name": str(row["buyer_name"]),
                "listing_id": int(row["listing_id"]) if row["listing_id"] is not None else None,
                "listing_title": str(row["listing_title"] or ""),
                "first_seen_at": str(row["first_seen_at"]),
                "last_message_at": row["last_message_at"],
                "message_count": int(row["message_count"] or 0),
                "last_message": str(row["last_message"] or ""),
            }
            for row in rows
        ]

    def get_unsold_summary(self) -> list[dict[str, Any]]:
        """Return active listings with days_unsold and distinct buyer inquiry_count."""
        active = self.list_active_listings()
        summary: list[dict[str, Any]] = []
        with self._connect() as conn:
            for listing in active:
                row = conn.execute(
                    """
                    SELECT COUNT(DISTINCT thread_id) AS cnt
                    FROM (
                        SELECT thread_id FROM buyers
                        WHERE listing_id = ? AND thread_id IS NOT NULL AND thread_id != ''
                        UNION
                        SELECT thread_id FROM messages
                        WHERE listing_id = ? AND direction = 'inbound' AND thread_id != ''
                    )
                    """,
                    (listing.id, listing.id),
                ).fetchone()
                inquiry_count = int(row["cnt"]) if row is not None else 0
                summary.append(
                    {
                        "id": listing.id,
                        "title": listing.title,
                        "price": listing.price,
                        "currency": listing.currency,
                        "status": listing.status,
                        "created_at": listing.created_at,
                        "listing_url": listing.listing_url,
                        "days_unsold": _days_since(listing.created_at),
                        "inquiry_count": inquiry_count,
                    }
                )
        return summary
