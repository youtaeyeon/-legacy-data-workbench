from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterator

from .domain import (
    AnalysisEvidence,
    Channel,
    ContentItem,
    ContentScript,
    EquipmentDelivery,
    EquipmentUsage,
    FieldChange,
    Hospital,
    HospitalInvestigation,
    HospitalReview,
    MarketingMaterial,
    PublicMaterial,
    VideoAnalysis,
)


INVESTIGATION_PENDING = "pending"
INVESTIGATION_COLLECTING = "collecting"
INVESTIGATION_COMPLETED = "completed"
INVESTIGATION_FAILED = "failed"
INVESTIGATION_CANCELLED = "cancelled"
INVESTIGATION_STATUSES = frozenset({
    INVESTIGATION_PENDING,
    INVESTIGATION_COLLECTING,
    INVESTIGATION_COMPLETED,
    INVESTIGATION_FAILED,
    INVESTIGATION_CANCELLED,
})


SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS hospitals (
    hospital_id TEXT PRIMARY KEY,
    hospital_name TEXT NOT NULL,
    region TEXT,
    address TEXT,
    contract_date TEXT,
    source_updated_at TEXT
);
CREATE TABLE IF NOT EXISTS hospital_summaries (
    hospital_id TEXT PRIMARY KEY REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
    summary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hospital_reviews (
    hospital_id TEXT PRIMARY KEY REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
    summary TEXT NOT NULL DEFAULT '',
    planning_memo TEXT NOT NULL DEFAULT '',
    review_status TEXT NOT NULL DEFAULT 'not_started',
    excluded_channels_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS hospital_changes (
    id INTEGER PRIMARY KEY,
    hospital_id TEXT NOT NULL REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
    field_name TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    changed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY,
    hospital_id TEXT NOT NULL REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
    product_name TEXT NOT NULL,
    delivery_date TEXT,
    quantity INTEGER NOT NULL,
    UNIQUE(hospital_id, product_name, delivery_date)
);
CREATE TABLE IF NOT EXISTS materials (
    id INTEGER PRIMARY KEY,
    hospital_id TEXT NOT NULL REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
    product_name TEXT NOT NULL,
    material_name TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    status TEXT NOT NULL,
    UNIQUE(hospital_id, product_name, material_name)
);
CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY,
    hospital_id TEXT NOT NULL REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    channel_name TEXT NOT NULL,
    url TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '원본',
    UNIQUE(hospital_id, platform, url)
);
CREATE TABLE IF NOT EXISTS channel_candidates (
    id INTEGER PRIMARY KEY,
    hospital_id TEXT NOT NULL REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    channel_name TEXT NOT NULL,
    url TEXT NOT NULL,
    evidence TEXT NOT NULL,
    confidence REAL NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending', 'approved', 'rejected')),
    UNIQUE(hospital_id, url)
);
CREATE TABLE IF NOT EXISTS contents (
    id INTEGER PRIMARY KEY,
    hospital_id TEXT NOT NULL REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    description TEXT NOT NULL,
    published_at TEXT,
    matched_product TEXT,
    relevance_status TEXT NOT NULL,
    evidence TEXT,
    UNIQUE(hospital_id, platform, url)
);
CREATE TABLE IF NOT EXISTS content_scripts (
    content_url TEXT PRIMARY KEY,
    script_text TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    usage_status TEXT NOT NULL DEFAULT '미활용',
    collected_at TEXT
);
CREATE TABLE IF NOT EXISTS public_materials (
    id INTEGER PRIMARY KEY,
    hospital_id TEXT NOT NULL REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    published_at TEXT,
    checked_at TEXT,
    channel_url TEXT,
    collection_status TEXT NOT NULL DEFAULT 'available',
    analysis_status TEXT NOT NULL DEFAULT 'not_applicable',
    analysis_scope TEXT NOT NULL DEFAULT 'metadata',
    summary TEXT NOT NULL DEFAULT '',
    treatments_json TEXT NOT NULL DEFAULT '[]',
    equipment_introduced_json TEXT NOT NULL DEFAULT '[]',
    equipment_usage_json TEXT NOT NULL DEFAULT '[]',
    care_methods_json TEXT NOT NULL DEFAULT '[]',
    consultation_methods_json TEXT NOT NULL DEFAULT '[]',
    reservation_methods_json TEXT NOT NULL DEFAULT '[]',
    topics_json TEXT NOT NULL DEFAULT '[]',
    evidence_json TEXT NOT NULL DEFAULT '[]',
    analysis_error TEXT NOT NULL DEFAULT '',
    UNIQUE(hospital_id, url)
);
CREATE TABLE IF NOT EXISTS public_collection_status (
    id INTEGER PRIMARY KEY,
    hospital_id TEXT NOT NULL REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    checked_at TEXT,
    UNIQUE(hospital_id, platform)
);
CREATE TABLE IF NOT EXISTS hospital_investigations (
    hospital_id TEXT PRIMARY KEY REFERENCES hospitals(hospital_id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pending',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    started_at TEXT,
    completed_at TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def _iso(value: date | datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _as_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value is not None else None


def _as_datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


def _as_temporal(value: str | None) -> date | datetime | None:
    if value is None:
        return None
    if "T" in value or " " in value:
        return datetime.fromisoformat(value)
    return date.fromisoformat(value)


def _json_value(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_list(value: str | None) -> list:
    if not value:
        return []
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return []
    return decoded if isinstance(decoded, list) else []


def _public_material_from_row(row: sqlite3.Row) -> PublicMaterial:
    usage = tuple(
        EquipmentUsage(
            str(item.get("equipment_name", "")),
            str(item.get("usage_frequency", "빈도 미확인")),
            str(item.get("evidence", "")),
        )
        for item in _json_list(row["equipment_usage_json"])
        if isinstance(item, dict) and str(item.get("equipment_name", "")).strip()
    )
    evidence = tuple(
        AnalysisEvidence(
            str(item.get("category", "general")),
            str(item.get("source_url", "")),
            str(item.get("quote", "")),
            item.get("start_seconds"),
            item.get("end_seconds"),
            str(item.get("claim", "")),
        )
        for item in _json_list(row["evidence_json"])
        if isinstance(item, dict) and str(item.get("source_url", "")).strip()
    )
    return PublicMaterial(
        hospital_id=row["hospital_id"],
        platform=row["platform"],
        title=row["title"],
        url=row["url"],
        description=row["description"],
        published_at=_as_temporal(row["published_at"]),
        checked_at=_as_temporal(row["checked_at"]),
        channel_url=row["channel_url"],
        collection_status=row["collection_status"],
        analysis_status=row["analysis_status"],
        analysis_scope=row["analysis_scope"],
        summary=row["summary"],
        treatments=tuple(str(item) for item in _json_list(row["treatments_json"])),
        equipment_introduced=tuple(str(item) for item in _json_list(row["equipment_introduced_json"])),
        equipment_usage=usage,
        care_methods=tuple(str(item) for item in _json_list(row["care_methods_json"])),
        consultation_methods=tuple(str(item) for item in _json_list(row["consultation_methods_json"])),
        reservation_methods=tuple(str(item) for item in _json_list(row["reservation_methods_json"])),
        topics=tuple(str(item) for item in _json_list(row["topics_json"])),
        evidence=evidence,
        analysis_error=row["analysis_error"],
    )


def _investigation_from_row(row: sqlite3.Row) -> HospitalInvestigation:
    status = row["status"] if row["status"] in INVESTIGATION_STATUSES else INVESTIGATION_PENDING
    return HospitalInvestigation(
        hospital_id=row["hospital_id"],
        status=status,
        attempt_count=int(row["attempt_count"] or 0),
        error=row["error"] or "",
        started_at=_as_datetime(row["started_at"]),
        completed_at=_as_datetime(row["completed_at"]),
        updated_at=_as_datetime(row["updated_at"]),
    )


class Repository:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._connection: sqlite3.Connection | None = None

    @property
    def connection(self) -> sqlite3.Connection:
        if self._connection is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._connection = sqlite3.connect(self.db_path, isolation_level=None, timeout=30.0)
            self._connection.row_factory = sqlite3.Row
            self._connection.execute("PRAGMA foreign_keys = ON")
        return self._connection

    def initialize(self) -> None:
        self.connection.executescript(SCHEMA)
        hospital_columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(hospitals)")}
        if "address" not in hospital_columns:
            self.connection.execute("ALTER TABLE hospitals ADD COLUMN address TEXT")
        channel_columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(channels)")}
        if "source" not in channel_columns:
            self.connection.execute("ALTER TABLE channels ADD COLUMN source TEXT NOT NULL DEFAULT '원본'")

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    @contextmanager
    def transaction(self) -> Iterator[None]:
        connection = self.connection
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            connection.rollback()
            raise
        else:
            connection.commit()

    def upsert_hospital(self, hospital: Hospital) -> None:
        self.connection.execute(
            """INSERT INTO hospitals (hospital_id, hospital_name, region, address, contract_date, source_updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(hospital_id) DO UPDATE SET
                 hospital_name=excluded.hospital_name,
                 region=excluded.region,
                 address=excluded.address,
                 contract_date=excluded.contract_date,
                 source_updated_at=excluded.source_updated_at""",
            (
                hospital.hospital_id,
                hospital.hospital_name,
                hospital.region,
                hospital.address,
                _iso(hospital.contract_date),
                _iso(hospital.source_updated_at),
            ),
        )

    def get_hospital(self, hospital_id: str) -> Hospital | None:
        row = self.connection.execute(
            "SELECT * FROM hospitals WHERE hospital_id = ?", (hospital_id,)
        ).fetchone()
        if row is None:
            return None
        return Hospital(
            row["hospital_id"],
            row["hospital_name"],
            row["region"],
            _as_date(row["contract_date"]),
            _as_datetime(row["source_updated_at"]),
            row["address"],
        )

    def list_hospitals(self) -> list[Hospital]:
        rows = self.connection.execute("SELECT * FROM hospitals ORDER BY hospital_id").fetchall()
        return [
            Hospital(
                row["hospital_id"],
                row["hospital_name"],
                row["region"],
                _as_date(row["contract_date"]),
                _as_datetime(row["source_updated_at"]),
                row["address"],
            )
            for row in rows
        ]

    def _has_saved_collection_evidence(self, hospital_id: str) -> bool:
        queries = (
            ("SELECT 1 FROM public_materials WHERE hospital_id=? LIMIT 1", (hospital_id,)),
            (
                "SELECT 1 FROM public_collection_status "
                "WHERE hospital_id=? AND status NOT IN ('failed', '') LIMIT 1",
                (hospital_id,),
            ),
            ("SELECT 1 FROM channels WHERE hospital_id=? AND source='자동 수집' LIMIT 1", (hospital_id,)),
            ("SELECT 1 FROM channel_candidates WHERE hospital_id=? LIMIT 1", (hospital_id,)),
        )
        return any(self.connection.execute(sql, params).fetchone() is not None for sql, params in queries)

    def get_hospital_investigation(self, hospital_id: str) -> HospitalInvestigation | None:
        row = self.connection.execute(
            "SELECT * FROM hospital_investigations WHERE hospital_id=?", (hospital_id,)
        ).fetchone()
        return _investigation_from_row(row) if row is not None else None

    def list_hospital_investigations(self) -> list[HospitalInvestigation]:
        rows = self.connection.execute(
            "SELECT * FROM hospital_investigations ORDER BY hospital_id"
        ).fetchall()
        return [_investigation_from_row(row) for row in rows]

    def ensure_hospital_investigation(
        self,
        hospital_id: str,
        *,
        reset: bool = False,
    ) -> tuple[HospitalInvestigation, bool]:
        """Create or normalize a persisted investigation state.

        A pre-feature database has no state rows. Existing collection evidence is
        treated as completed; otherwise the hospital remains eligible for retry.
        A collecting row from a crashed run is deliberately made pending so the
        next invocation can resume it.
        """

        row = self.connection.execute(
            "SELECT * FROM hospital_investigations WHERE hospital_id=?", (hospital_id,)
        ).fetchone()
        now = datetime.now(timezone.utc)
        changed = False
        if row is None:
            status = INVESTIGATION_COMPLETED if self._has_saved_collection_evidence(hospital_id) else INVESTIGATION_PENDING
            completed_at = _iso(now) if status == INVESTIGATION_COMPLETED else None
            self.connection.execute(
                """INSERT INTO hospital_investigations
                   (hospital_id, status, attempt_count, error, completed_at, updated_at)
                   VALUES (?, ?, 0, '', ?, ?)""",
                (hospital_id, status, completed_at, _iso(now)),
            )
            changed = True
        else:
            status = row["status"]
            if status not in INVESTIGATION_STATUSES or status == INVESTIGATION_COLLECTING:
                self.connection.execute(
                    """UPDATE hospital_investigations
                       SET status=?, error=?, completed_at=NULL, updated_at=?
                       WHERE hospital_id=?""",
                    (
                        INVESTIGATION_PENDING,
                        "이전 실행이 중단되어 다시 시도합니다." if status == INVESTIGATION_COLLECTING else "",
                        _iso(now),
                        hospital_id,
                    ),
                )
                changed = True
            elif reset and status != INVESTIGATION_PENDING:
                self.connection.execute(
                    """UPDATE hospital_investigations
                       SET status=?, error='', completed_at=NULL, updated_at=?
                       WHERE hospital_id=?""",
                    (INVESTIGATION_PENDING, _iso(now), hospital_id),
                )
                changed = True
        current = self.get_hospital_investigation(hospital_id)
        assert current is not None
        return current, changed

    def begin_hospital_investigation(self, hospital_id: str) -> HospitalInvestigation:
        self.ensure_hospital_investigation(hospital_id)
        now = datetime.now(timezone.utc)
        self.connection.execute(
            """UPDATE hospital_investigations
               SET status=?, attempt_count=attempt_count+1, error='', started_at=?,
                   completed_at=NULL, updated_at=?
               WHERE hospital_id=?""",
            (INVESTIGATION_COLLECTING, _iso(now), _iso(now), hospital_id),
        )
        result = self.get_hospital_investigation(hospital_id)
        assert result is not None
        return result

    def complete_hospital_investigation(self, hospital_id: str) -> HospitalInvestigation:
        now = datetime.now(timezone.utc)
        self.connection.execute(
            """UPDATE hospital_investigations
               SET status=?, error='', completed_at=?, updated_at=?
               WHERE hospital_id=?""",
            (INVESTIGATION_COMPLETED, _iso(now), _iso(now), hospital_id),
        )
        result = self.get_hospital_investigation(hospital_id)
        assert result is not None
        return result

    def fail_hospital_investigation(self, hospital_id: str, error: str) -> HospitalInvestigation:
        now = datetime.now(timezone.utc)
        self.connection.execute(
            """UPDATE hospital_investigations
               SET status=?, error=?, completed_at=NULL, updated_at=?
               WHERE hospital_id=?""",
            (INVESTIGATION_FAILED, str(error)[:300], _iso(now), hospital_id),
        )
        result = self.get_hospital_investigation(hospital_id)
        assert result is not None
        return result

    def cancel_hospital_investigation(self, hospital_id: str, reason: str = "사용자가 취소했습니다.") -> HospitalInvestigation:
        now = datetime.now(timezone.utc)
        self.connection.execute(
            """UPDATE hospital_investigations
               SET status=?, error=?, completed_at=NULL, updated_at=?
               WHERE hospital_id=?""",
            (INVESTIGATION_CANCELLED, str(reason)[:300], _iso(now), hospital_id),
        )
        result = self.get_hospital_investigation(hospital_id)
        assert result is not None
        return result

    def get_hospital_summary(self, hospital_id: str) -> str | None:
        row = self.connection.execute(
            "SELECT summary FROM hospital_summaries WHERE hospital_id=?", (hospital_id,)
        ).fetchone()
        return row["summary"] if row is not None else None

    def save_hospital_summary(self, hospital_id: str, summary: str) -> None:
        self.connection.execute(
            """INSERT INTO hospital_summaries (hospital_id, summary) VALUES (?, ?)
               ON CONFLICT(hospital_id) DO UPDATE SET summary=excluded.summary""",
            (hospital_id, summary),
        )

    def get_hospital_review(self, hospital_id: str) -> HospitalReview:
        row = self.connection.execute(
            "SELECT * FROM hospital_reviews WHERE hospital_id=?", (hospital_id,)
        ).fetchone()
        if row is None:
            return HospitalReview(
                hospital_id=hospital_id,
                summary=self.get_hospital_summary(hospital_id) or "",
            )
        status = row["review_status"]
        if status not in {"not_started", "in_review", "approved"}:
            status = "not_started"
        excluded = tuple(
            dict.fromkeys(
                str(item).strip()
                for item in _json_list(row["excluded_channels_json"])
                if str(item).strip()
            )
        )
        return HospitalReview(
            hospital_id=hospital_id,
            summary=row["summary"],
            planning_memo=row["planning_memo"],
            review_status=status,
            excluded_channels=excluded,
            updated_at=_as_datetime(row["updated_at"]),
        )

    def save_hospital_review(self, review: HospitalReview) -> HospitalReview:
        status = review.review_status if review.review_status in {"not_started", "in_review", "approved"} else "not_started"
        excluded = tuple(dict.fromkeys(str(url).strip() for url in review.excluded_channels if str(url).strip()))
        updated_at = review.updated_at or datetime.now(timezone.utc)
        self.connection.execute(
            """INSERT INTO hospital_reviews (
                   hospital_id, summary, planning_memo, review_status, excluded_channels_json, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(hospital_id) DO UPDATE SET
                   summary=excluded.summary,
                   planning_memo=excluded.planning_memo,
                   review_status=excluded.review_status,
                   excluded_channels_json=excluded.excluded_channels_json,
                   updated_at=excluded.updated_at""",
            (
                review.hospital_id,
                str(review.summary or ""),
                str(review.planning_memo or ""),
                status,
                _json_value(list(excluded)),
                _iso(updated_at),
            ),
        )
        return HospitalReview(
            hospital_id=review.hospital_id,
            summary=str(review.summary or ""),
            planning_memo=str(review.planning_memo or ""),
            review_status=status,
            excluded_channels=excluded,
            updated_at=updated_at,
        )

    def record_change(self, change: FieldChange) -> None:
        self.connection.execute(
            "INSERT INTO hospital_changes (hospital_id, field_name, old_value, new_value) VALUES (?, ?, ?, ?)",
            (change.hospital_id, change.field_name, change.old_value, change.new_value),
        )

    def list_changes(self, hospital_id: str) -> list[FieldChange]:
        rows = self.connection.execute(
            "SELECT hospital_id, field_name, old_value, new_value FROM hospital_changes WHERE hospital_id=? ORDER BY id",
            (hospital_id,),
        ).fetchall()
        return [FieldChange(row["hospital_id"], row["field_name"], row["old_value"], row["new_value"]) for row in rows]

    def add_delivery(self, delivery: EquipmentDelivery) -> bool:
        values = (delivery.hospital_id, delivery.product_name, _iso(delivery.delivery_date), delivery.quantity)
        old = self.connection.execute(
            "SELECT delivery_date, quantity FROM deliveries WHERE hospital_id=? AND product_name=? AND delivery_date IS ?",
            (delivery.hospital_id, delivery.product_name, _iso(delivery.delivery_date)),
        ).fetchone()
        if old is not None and (old["delivery_date"], old["quantity"]) == (values[2], values[3]):
            return False
        self.connection.execute(
            """INSERT INTO deliveries (hospital_id, product_name, delivery_date, quantity)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(hospital_id, product_name, delivery_date) DO UPDATE SET quantity=excluded.quantity""",
            values,
        )
        return True

    def list_deliveries(self, hospital_id: str) -> list[EquipmentDelivery]:
        rows = self.connection.execute(
            "SELECT * FROM deliveries WHERE hospital_id=? ORDER BY id", (hospital_id,)
        ).fetchall()
        return [EquipmentDelivery(row["hospital_id"], row["product_name"], _as_date(row["delivery_date"]), row["quantity"]) for row in rows]

    def add_material(self, material: MarketingMaterial) -> bool:
        values = (material.hospital_id, material.product_name, material.material_name, material.quantity, material.status)
        old = self.connection.execute(
            "SELECT quantity, status FROM materials WHERE hospital_id=? AND product_name=? AND material_name=?",
            values[:3],
        ).fetchone()
        if old is not None and (old["quantity"], old["status"]) == (values[3], values[4]):
            return False
        self.connection.execute(
            """INSERT INTO materials (hospital_id, product_name, material_name, quantity, status)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(hospital_id, product_name, material_name) DO UPDATE SET
                 quantity=excluded.quantity, status=excluded.status""",
            values,
        )
        return True

    def list_materials(self, hospital_id: str) -> list[MarketingMaterial]:
        rows = self.connection.execute(
            "SELECT * FROM materials WHERE hospital_id=? ORDER BY id", (hospital_id,)
        ).fetchall()
        return [MarketingMaterial(row["hospital_id"], row["product_name"], row["material_name"], row["quantity"], row["status"]) for row in rows]

    def add_channel(self, channel: Channel) -> bool:
        old = self.connection.execute(
            "SELECT channel_name FROM channels WHERE hospital_id=? AND platform=? AND url=?",
            (channel.hospital_id, channel.platform, channel.url),
        ).fetchone()
        if old is not None and old["channel_name"] == channel.channel_name:
            return False
        self.connection.execute(
            """INSERT INTO channels (hospital_id, platform, channel_name, url)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(hospital_id, platform, url) DO UPDATE SET channel_name=excluded.channel_name""",
            (channel.hospital_id, channel.platform, channel.channel_name, channel.url),
        )
        return True

    def list_channels(self, hospital_id: str) -> list[Channel]:
        rows = self.connection.execute(
            "SELECT * FROM channels WHERE hospital_id=? ORDER BY id", (hospital_id,)
        ).fetchall()
        return [Channel(row["hospital_id"], row["platform"], row["channel_name"], row["url"]) for row in rows]

    def add_auto_channel(self, channel: Channel) -> None:
        self.connection.execute(
            """INSERT INTO channels (hospital_id, platform, channel_name, url, source)
               VALUES (?, ?, ?, ?, '자동 수집')
               ON CONFLICT(hospital_id, platform, url) DO UPDATE SET
                 channel_name=excluded.channel_name, source='자동 수집'""",
            (channel.hospital_id, channel.platform, channel.channel_name, channel.url),
        )

    def save_channel_candidate(
        self, hospital_id: str, platform: str, channel_name: str, url: str,
        evidence: str, confidence: float,
    ) -> int | None:
        cursor = self.connection.execute(
            """INSERT OR IGNORE INTO channel_candidates
               (hospital_id, platform, channel_name, url, evidence, confidence, status)
               VALUES (?, ?, ?, ?, ?, ?, 'pending')""",
            (hospital_id, platform, channel_name, url, evidence, confidence),
        )
        return cursor.lastrowid if cursor.rowcount else None

    def list_channel_candidates(self, hospital_id: str, status: str | None = None) -> list[sqlite3.Row]:
        if status is None:
            rows = self.connection.execute(
                "SELECT * FROM channel_candidates WHERE hospital_id=? ORDER BY id", (hospital_id,)
            )
        else:
            rows = self.connection.execute(
                "SELECT * FROM channel_candidates WHERE hospital_id=? AND status=? ORDER BY id",
                (hospital_id, status),
            )
        return list(rows.fetchall())

    def set_channel_candidate_status(self, candidate_id: int, status: str) -> bool:
        cursor = self.connection.execute(
            "UPDATE channel_candidates SET status=? WHERE id=? AND status='pending'",
            (status, candidate_id),
        )
        return cursor.rowcount == 1

    def add_content(self, content: ContentItem) -> bool:
        values = (
            content.hospital_id,
            content.platform,
            content.title,
            content.url,
            content.description,
            _iso(content.published_at),
            content.matched_product,
            content.relevance_status,
            content.evidence,
        )
        old = self.connection.execute(
            """SELECT title, description, published_at, matched_product, relevance_status, evidence
               FROM contents WHERE hospital_id=? AND platform=? AND url=?""",
            (content.hospital_id, content.platform, content.url),
        ).fetchone()
        if old is not None and tuple(old[key] for key in (
            "title", "description", "published_at", "matched_product", "relevance_status", "evidence"
        )) == (values[2], values[4], values[5], values[6], values[7], values[8]):
            return False
        self.connection.execute(
            """INSERT INTO contents
               (hospital_id, platform, title, url, description, published_at, matched_product, relevance_status, evidence)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(hospital_id, platform, url) DO UPDATE SET
                 title=excluded.title, description=excluded.description, published_at=excluded.published_at,
                 matched_product=excluded.matched_product, relevance_status=excluded.relevance_status,
                 evidence=excluded.evidence""",
            values,
        )
        return True

    def upsert_script(self, script: ContentScript) -> bool:
        old = self.connection.execute("SELECT * FROM content_scripts WHERE content_url=?", (script.content_url,)).fetchone()
        values = (script.script_text, script.summary or (old["summary"] if old else ""), script.usage_status, _iso(script.collected_at))
        columns = ("script_text", "summary", "usage_status", "collected_at")
        if old is not None and tuple(old[key] for key in columns) == values:
            return False
        self.connection.execute(
            """INSERT INTO content_scripts (content_url, script_text, summary, usage_status, collected_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(content_url) DO UPDATE SET script_text=excluded.script_text,
                 summary=excluded.summary, usage_status=excluded.usage_status, collected_at=excluded.collected_at""",
            (script.content_url, *values),
        )
        return old is not None

    def list_scripts(self) -> list[ContentScript]:
        rows = self.connection.execute("SELECT * FROM content_scripts ORDER BY content_url").fetchall()
        return [ContentScript(row["content_url"], row["script_text"], row["summary"], row["usage_status"], _as_date(row["collected_at"])) for row in rows]

    def list_contents(self, hospital_id: str) -> list[ContentItem]:
        rows = self.connection.execute(
            "SELECT * FROM contents WHERE hospital_id=? ORDER BY id", (hospital_id,)
        ).fetchall()
        return [
            ContentItem(
                row["hospital_id"], row["platform"], row["title"], row["url"], row["description"],
                _as_date(row["published_at"]), row["matched_product"], row["relevance_status"], row["evidence"],
            )
            for row in rows
        ]

    def save_public_material(self, material: PublicMaterial) -> None:
        self.connection.execute(
            """INSERT INTO public_materials (
                   hospital_id, platform, title, url, description, published_at, checked_at,
                   channel_url, collection_status, analysis_status, analysis_scope, summary,
                   treatments_json, equipment_introduced_json, equipment_usage_json,
                   care_methods_json, consultation_methods_json, reservation_methods_json,
                   topics_json, evidence_json, analysis_error
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(hospital_id, url) DO UPDATE SET
                   platform=excluded.platform, title=excluded.title, description=excluded.description,
                   published_at=excluded.published_at, checked_at=excluded.checked_at,
                   channel_url=excluded.channel_url, collection_status=excluded.collection_status,
                   analysis_status=excluded.analysis_status, analysis_scope=excluded.analysis_scope,
                   summary=excluded.summary, treatments_json=excluded.treatments_json,
                   equipment_introduced_json=excluded.equipment_introduced_json,
                   equipment_usage_json=excluded.equipment_usage_json, care_methods_json=excluded.care_methods_json,
                   consultation_methods_json=excluded.consultation_methods_json,
                   reservation_methods_json=excluded.reservation_methods_json, topics_json=excluded.topics_json,
                   evidence_json=excluded.evidence_json, analysis_error=excluded.analysis_error""",
            (
                material.hospital_id,
                material.platform,
                material.title,
                material.url,
                material.description,
                _iso(material.published_at),
                _iso(material.checked_at),
                material.channel_url,
                material.collection_status,
                material.analysis_status,
                material.analysis_scope,
                material.summary,
                _json_value(list(material.treatments)),
                _json_value(list(material.equipment_introduced)),
                _json_value([
                    {
                        "equipment_name": item.equipment_name,
                        "usage_frequency": item.usage_frequency,
                        "evidence": item.evidence,
                    }
                    for item in material.equipment_usage
                ]),
                _json_value(list(material.care_methods)),
                _json_value(list(material.consultation_methods)),
                _json_value(list(material.reservation_methods)),
                _json_value(list(material.topics)),
                _json_value([
                    {
                        "category": item.category,
                        "source_url": item.source_url,
                        "quote": item.quote,
                        "start_seconds": item.start_seconds,
                        "end_seconds": item.end_seconds,
                        "claim": item.claim,
                    }
                    for item in material.evidence
                ]),
                material.analysis_error,
            ),
        )

    def get_public_material(self, hospital_id: str, url: str) -> PublicMaterial | None:
        row = self.connection.execute(
            "SELECT * FROM public_materials WHERE hospital_id=? AND url=?",
            (hospital_id, url),
        ).fetchone()
        return _public_material_from_row(row) if row is not None else None

    def list_public_materials(self, hospital_id: str) -> list[PublicMaterial]:
        rows = self.connection.execute(
            "SELECT * FROM public_materials WHERE hospital_id=? ORDER BY id", (hospital_id,)
        ).fetchall()
        return [_public_material_from_row(row) for row in rows]

    def save_video_analysis(self, hospital_id: str, analysis: VideoAnalysis) -> bool:
        material = self.get_public_material(hospital_id, analysis.material_url)
        if material is None:
            return False
        self.save_public_material(
            replace(
                material,
                analysis_status=analysis.analysis_status,
                analysis_scope=analysis.analysis_scope,
                summary=analysis.summary or material.summary,
                treatments=analysis.treatments,
                equipment_introduced=analysis.equipment_introduced,
                equipment_usage=analysis.equipment_usage,
                care_methods=analysis.care_methods,
                consultation_methods=analysis.consultation_methods,
                reservation_methods=analysis.reservation_methods,
                topics=analysis.topics,
                evidence=analysis.evidence,
                analysis_error=analysis.error_message,
            )
        )
        return True

    def save_public_collection_status(
        self,
        hospital_id: str,
        platform: str,
        status: str,
        reason: str = "",
        checked_at: date | datetime | None = None,
    ) -> None:
        self.connection.execute(
            """INSERT INTO public_collection_status (hospital_id, platform, status, reason, checked_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(hospital_id, platform) DO UPDATE SET
                 status=excluded.status, reason=excluded.reason, checked_at=excluded.checked_at""",
            (
                hospital_id,
                platform,
                status,
                reason,
                _iso(checked_at or datetime.now(timezone.utc)),
            ),
        )

    def clear_public_collection_failure(self, hospital_id: str, platform: str = "공개 자료") -> None:
        self.connection.execute(
            "DELETE FROM public_collection_status WHERE hospital_id=? AND platform=? AND status='failed'",
            (hospital_id, platform),
        )

    def list_public_collection_status(self, hospital_id: str) -> list[sqlite3.Row]:
        rows = self.connection.execute(
            "SELECT * FROM public_collection_status WHERE hospital_id=? ORDER BY id",
            (hospital_id,),
        ).fetchall()
        return list(rows)
