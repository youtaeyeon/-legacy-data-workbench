from __future__ import annotations

import json
import math
import re
import unicodedata
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from .channel_discovery import AccessRestriction
from .domain import AnalysisEvidence, EquipmentUsage, PublicMaterial, VideoAnalysis
from .providers import ProviderRequestError


COLLECTION_AVAILABLE = "available"
COLLECTION_ACCESS_RESTRICTED = "access_restricted"
COLLECTION_FAILED = "failed"

ANALYSIS_NOT_APPLICABLE = "not_applicable"
ANALYSIS_NOT_REQUESTED = "not_requested"
ANALYSIS_COMPLETED = "completed"
ANALYSIS_METADATA_ONLY = "metadata_only"
ANALYSIS_PARTIAL = "partial"
ANALYSIS_ACCESS_RESTRICTED = "access_restricted"
ANALYSIS_FAILED = "failed"

ANALYSIS_SCOPE_AUDIO_VISUAL = "audio_visual"
ANALYSIS_SCOPE_TRANSCRIPT = "transcript"
ANALYSIS_SCOPE_METADATA = "metadata"
ANALYSIS_SCOPE_PARTIAL = "partial"
ANALYSIS_SCOPE_UNAVAILABLE = "unavailable"

ANALYSIS_STATUS_LABELS = {
    ANALYSIS_NOT_APPLICABLE: "영상 아님",
    ANALYSIS_NOT_REQUESTED: "분석 대기",
    ANALYSIS_COMPLETED: "음성·화면 분석 완료",
    ANALYSIS_METADATA_ONLY: "메타데이터만 확보",
    ANALYSIS_PARTIAL: "부분 분석",
    ANALYSIS_ACCESS_RESTRICTED: "접근 제한",
    ANALYSIS_FAILED: "분석 실패",
}

ANALYSIS_SCOPE_LABELS = {
    ANALYSIS_SCOPE_AUDIO_VISUAL: "음성·화면",
    ANALYSIS_SCOPE_TRANSCRIPT: "자막·텍스트",
    ANALYSIS_SCOPE_METADATA: "제목·설명·메타데이터",
    ANALYSIS_SCOPE_PARTIAL: "부분 범위",
    ANALYSIS_SCOPE_UNAVAILABLE: "확보 불가",
}

_PLATFORM_ALIASES = {
    "youtube": "유튜브",
    "youtube.com": "유튜브",
    "유튜브": "유튜브",
    "instagram": "인스타그램",
    "instagram.com": "인스타그램",
    "인스타그램": "인스타그램",
    "facebook": "페이스북",
    "facebook.com": "페이스북",
    "페이스북": "페이스북",
    "threads": "스레드",
    "threads.net": "스레드",
    "스레드": "스레드",
    "blog": "네이버 블로그",
    "naver blog": "네이버 블로그",
    "네이버 블로그": "네이버 블로그",
    "tiktok": "틱톡",
    "틱톡": "틱톡",
    "kakao": "카카오톡 채널",
    "카카오톡 채널": "카카오톡 채널",
    "homepage": "홈페이지",
    "website": "홈페이지",
    "홈페이지": "홈페이지",
}

_PLATFORM_DOMAINS = {
    "유튜브": ("youtube.com", "youtu.be"),
    "인스타그램": ("instagram.com",),
    "페이스북": ("facebook.com",),
    "스레드": ("threads.net", "threads.com"),
    "네이버 블로그": ("blog.naver.com",),
    "틱톡": ("tiktok.com",),
    "카카오톡 채널": ("pf.kakao.com",),
}

_FIELD_EVIDENCE_CATEGORIES: dict[str, frozenset[str]] = {
    "treatments": frozenset({
        "treatment", "treatments", "procedure", "procedures", "치료", "시술", "치료·시술",
    }),
    "equipment_introduced": frozenset({
        "equipment_introduced", "equipment", "device", "devices", "장비", "공개 소개 장비",
    }),
    "equipment_usage": frozenset({
        "equipment_usage", "usage", "usage_frequency", "사용 빈도", "실제 사용 빈도",
    }),
    "care_methods": frozenset({
        "care_method", "care_methods", "treatment_method", "treatment_methods",
        "진료", "진료 방식",
    }),
    "consultation_methods": frozenset({
        "consultation_method", "consultation_methods", "consultation",
        "상담", "상담 방식",
    }),
    "reservation_methods": frozenset({
        "reservation_method", "reservation_methods", "reservation", "booking", "booking_methods",
        "예약", "예약 방식",
    }),
    "topics": frozenset({
        "topic", "topics", "content_topic", "content_topics", "주제", "콘텐츠 주제",
    }),
}

UNVERIFIED_CLAIMS_NOTICE = "유효한 근거(출처 URL·영상 시간대)가 없는 항목은 제외했습니다."


def _extract_json_object(response: str | dict[str, Any]) -> dict[str, Any]:
    if isinstance(response, dict):
        return response
    payload = str(response).strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)\s*(?:```|$)", payload, re.DOTALL | re.IGNORECASE)
    if fenced:
        payload = fenced.group(1)
    try:
        value = json.loads(payload)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        value = None
        for index, character in enumerate(payload):
            if character != "{":
                continue
            try:
                value, _ = decoder.raw_decode(payload[index:])
                break
            except json.JSONDecodeError:
                continue
        if value is None:
            raise ProviderRequestError("공개 자료 분석 응답 형식이 올바르지 않습니다.") from None
    if not isinstance(value, dict):
        raise ProviderRequestError("공개 자료 분석 응답은 JSON 객체여야 합니다.")
    return value


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _text_list(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        text = _text(item)
        key = text.casefold()
        if text and key not in seen:
            result.append(text)
            seen.add(key)
    return tuple(result)


def _normalize_platform(value: Any) -> str:
    raw = _text(value)
    return _PLATFORM_ALIASES.get(raw.casefold(), raw)


def _safe_url(value: Any) -> str | None:
    url = _text(value)
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or any(character in url for character in "\r\n\t")
    ):
        return None
    return parsed.geturl()


def _valid_material_url(platform: str, url: str) -> bool:
    if platform not in _PLATFORM_DOMAINS:
        return True
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in _PLATFORM_DOMAINS[platform])


def _parse_temporal(value: Any) -> date | datetime | None:
    if isinstance(value, (datetime, date)):
        return value
    raw = _text(value)
    if not raw:
        return None
    try:
        if "T" in raw or " " in raw:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _parse_seconds(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        if isinstance(value, str) and ":" in value:
            parts = value.strip().split(":")
            if len(parts) > 3:
                return None
            seconds = 0.0
            for part in parts:
                seconds = seconds * 60 + float(part)
        else:
            seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _parse_equipment_usage(value: Any) -> tuple[EquipmentUsage, ...]:
    if isinstance(value, dict):
        value = [
            {"equipment_name": name, "usage_frequency": frequency}
            for name, frequency in value.items()
        ]
    if not isinstance(value, (list, tuple)):
        return ()
    result: list[EquipmentUsage] = []
    seen: set[str] = set()
    for item in value:
        if isinstance(item, str):
            name, frequency, evidence = _text(item), "빈도 미확인", ""
        elif isinstance(item, dict):
            name = _text(item.get("equipment_name") or item.get("equipment") or item.get("name"))
            frequency = _text(item.get("usage_frequency") or item.get("frequency") or item.get("usage")) or "빈도 미확인"
            evidence = _text(item.get("evidence"))
        else:
            continue
        key = name.casefold()
        if name and key not in seen:
            result.append(EquipmentUsage(name, frequency, evidence))
            seen.add(key)
    return tuple(result)


def requires_timestamp_evidence(is_video: bool, analysis_scope: str) -> bool:
    return is_video and analysis_scope in {ANALYSIS_SCOPE_AUDIO_VISUAL, ANALYSIS_SCOPE_TRANSCRIPT}


def is_valid_evidence(evidence: AnalysisEvidence, *, require_timestamp: bool = False) -> bool:
    if _safe_url(evidence.source_url) is None:
        return False
    start = evidence.start_seconds
    end = evidence.end_seconds
    if start is not None and (not math.isfinite(start) or start < 0):
        return False
    if end is not None and (not math.isfinite(end) or end < 0):
        return False
    if end is not None and start is None:
        return False
    if start is not None and end is not None and end < start:
        return False
    if require_timestamp and start is None:
        return False
    return True


def valid_evidence_entries(
    evidence: tuple[AnalysisEvidence, ...] | list[AnalysisEvidence],
    *,
    require_timestamp: bool = False,
) -> tuple[AnalysisEvidence, ...]:
    return tuple(item for item in evidence if is_valid_evidence(item, require_timestamp=require_timestamp))


def _evidence_matches_field(evidence: AnalysisEvidence, field_name: str) -> bool:
    allowed = _FIELD_EVIDENCE_CATEGORIES.get(field_name)
    if not allowed:
        return False
    category = _text(evidence.category).casefold()
    return category in allowed or category.replace(" ", "_") in allowed


def has_verified_evidence(
    evidence: tuple[AnalysisEvidence, ...] | list[AnalysisEvidence],
    field_name: str,
    *,
    require_timestamp: bool = False,
) -> bool:
    return any(
        is_valid_evidence(item, require_timestamp=require_timestamp)
        and _evidence_matches_field(item, field_name)
        for item in evidence
    )


def _claim_key(value: Any) -> str:
    normalized = unicodedata.normalize("NFKC", _text(value)).casefold()
    return "".join(character for character in normalized if character.isalnum())


def _claim_value_key(value: Any) -> str:
    if isinstance(value, EquipmentUsage):
        return _claim_key(value.equipment_name)
    return _claim_key(value)


def _field_evidence(
    evidence: tuple[AnalysisEvidence, ...] | list[AnalysisEvidence],
    field_name: str,
    *,
    require_timestamp: bool = False,
) -> tuple[AnalysisEvidence, ...]:
    return tuple(
        item
        for item in evidence
        if is_valid_evidence(item, require_timestamp=require_timestamp)
        and _evidence_matches_field(item, field_name)
    )


def verified_claims(
    values: tuple[str, ...] | list[str],
    field_name: str,
    evidence: tuple[AnalysisEvidence, ...] | list[AnalysisEvidence],
    *,
    require_timestamp: bool = False,
) -> tuple[str, ...]:
    """Return only values with a source mapped to that exact claim.

    A category-only evidence item remains compatible with the old response shape
    when the field contains exactly one value. Once a field contains multiple
    values, the provider must supply ``evidence.claim`` for every value; a single
    field-level source is never promoted to evidence for all values.
    """

    normalized_values = tuple(values)
    if not normalized_values:
        return ()
    field_evidence = _field_evidence(evidence, field_name, require_timestamp=require_timestamp)
    if not field_evidence:
        return ()
    explicit_claims = {
        _claim_key(item.claim)
        for item in field_evidence
        if _claim_key(item.claim)
    }
    if explicit_claims:
        return tuple(value for value in normalized_values if _claim_value_key(value) in explicit_claims)
    return normalized_values if len(normalized_values) == 1 else ()


def verified_equipment_usage(
    values: tuple[EquipmentUsage, ...] | list[EquipmentUsage],
    evidence: tuple[AnalysisEvidence, ...] | list[AnalysisEvidence],
    *,
    require_timestamp: bool = False,
) -> tuple[EquipmentUsage, ...]:
    """Return only equipment observations mapped to their equipment-name claim."""

    normalized_values = tuple(values)
    if not normalized_values:
        return ()
    field_evidence = _field_evidence(evidence, "equipment_usage", require_timestamp=require_timestamp)
    if not field_evidence:
        return ()
    explicit_claims = {
        _claim_key(item.claim)
        for item in field_evidence
        if _claim_key(item.claim)
    }
    if explicit_claims:
        return tuple(
            value for value in normalized_values if _claim_value_key(value) in explicit_claims
        )
    return normalized_values if len(normalized_values) == 1 else ()


def verified_evidence_entries(
    evidence: tuple[AnalysisEvidence, ...] | list[AnalysisEvidence],
    field_values: dict[str, tuple[Any, ...]],
    *,
    require_timestamp: bool = False,
) -> tuple[AnalysisEvidence, ...]:
    """Keep evidence that supports one of the already verified field values."""

    verified: list[AnalysisEvidence] = []
    for item in valid_evidence_entries(evidence, require_timestamp=require_timestamp):
        for field_name, values in field_values.items():
            if not values or not _evidence_matches_field(item, field_name):
                continue
            claim = _claim_key(item.claim)
            if (claim and any(_claim_value_key(value) == claim for value in values)) or (
                not claim and len(values) == 1
            ):
                verified.append(item)
                break
    return tuple(verified)


def _filter_verified_claims(
    *,
    treatments: tuple[str, ...],
    equipment_introduced: tuple[str, ...],
    equipment_usage: tuple[EquipmentUsage, ...],
    care_methods: tuple[str, ...],
    consultation_methods: tuple[str, ...],
    reservation_methods: tuple[str, ...],
    topics: tuple[str, ...],
    evidence: tuple[AnalysisEvidence, ...],
    require_timestamp: bool,
) -> tuple[
    tuple[str, ...],
    tuple[str, ...],
    tuple[EquipmentUsage, ...],
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
]:
    dropped = False

    def keep(field_name: str, values: tuple[str, ...]) -> tuple[str, ...]:
        nonlocal dropped
        if not values:
            return ()
        verified = verified_claims(
            values,
            field_name,
            evidence,
            require_timestamp=require_timestamp,
        )
        dropped = dropped or len(verified) != len(values)
        return verified

    verified_usage = verified_equipment_usage(
        equipment_usage,
        evidence,
        require_timestamp=require_timestamp,
    )
    dropped = dropped or len(verified_usage) != len(equipment_usage)

    return (
        keep("treatments", treatments),
        keep("equipment_introduced", equipment_introduced),
        verified_usage,
        keep("care_methods", care_methods),
        keep("consultation_methods", consultation_methods),
        keep("reservation_methods", reservation_methods),
        keep("topics", topics),
        dropped,
    )


def _parse_evidence(value: Any, *, require_timestamp: bool = False) -> tuple[AnalysisEvidence, ...]:
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return ()
    result: list[AnalysisEvidence] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        source_url = _safe_url(item.get("source_url") or item.get("url"))
        if source_url is None:
            continue
        category = _text(item.get("category") or item.get("field") or item.get("type")) or "general"
        quote = _text(item.get("quote") or item.get("evidence"))
        raw_start = item.get("start_seconds", item.get("start", item.get("timestamp_start")))
        raw_end = item.get("end_seconds", item.get("end", item.get("timestamp_end")))
        start = _parse_seconds(raw_start)
        end = _parse_seconds(raw_end)
        if raw_start not in (None, "") and start is None:
            continue
        if raw_end not in (None, "") and end is None:
            continue
        claim = _text(
            item.get("claim")
            or item.get("value")
            or item.get("claim_value")
            or item.get("for")
        )
        entry = AnalysisEvidence(category, source_url, quote, start, end, claim)
        if not is_valid_evidence(entry, require_timestamp=require_timestamp):
            continue
        result.append(entry)
    return tuple(result)


def _status(value: Any) -> str:
    value = _text(value).casefold()
    aliases = {
        "success": ANALYSIS_COMPLETED,
        "complete": ANALYSIS_COMPLETED,
        "completed": ANALYSIS_COMPLETED,
        "metadata": ANALYSIS_METADATA_ONLY,
        "metadata_only": ANALYSIS_METADATA_ONLY,
        "title_description": ANALYSIS_METADATA_ONLY,
        "transcript": ANALYSIS_PARTIAL,
        "partial": ANALYSIS_PARTIAL,
        "access_restricted": ANALYSIS_ACCESS_RESTRICTED,
        "restricted": ANALYSIS_ACCESS_RESTRICTED,
        "failed": ANALYSIS_FAILED,
        "error": ANALYSIS_FAILED,
        "not_requested": ANALYSIS_NOT_REQUESTED,
        "not_analyzed": ANALYSIS_NOT_REQUESTED,
    }
    return aliases.get(value, value or ANALYSIS_METADATA_ONLY)


def _scope(value: Any) -> str:
    value = _text(value).casefold()
    aliases = {
        "audio": ANALYSIS_SCOPE_AUDIO_VISUAL,
        "audio_visual": ANALYSIS_SCOPE_AUDIO_VISUAL,
        "audio+visual": ANALYSIS_SCOPE_AUDIO_VISUAL,
        "audio_visual_analysis": ANALYSIS_SCOPE_AUDIO_VISUAL,
        "transcript": ANALYSIS_SCOPE_TRANSCRIPT,
        "subtitles": ANALYSIS_SCOPE_TRANSCRIPT,
        "subtitle": ANALYSIS_SCOPE_TRANSCRIPT,
        "metadata": ANALYSIS_SCOPE_METADATA,
        "title_description": ANALYSIS_SCOPE_METADATA,
        "partial": ANALYSIS_SCOPE_PARTIAL,
        "unavailable": ANALYSIS_SCOPE_UNAVAILABLE,
    }
    return aliases.get(value, value or ANALYSIS_SCOPE_METADATA)


def _analysis_from_mapping(data: dict[str, Any], material_url: str, *, is_video: bool = True) -> VideoAnalysis:
    status = _status(data.get("analysis_status", data.get("status")))
    scope = _scope(data.get("analysis_scope", data.get("scope")))
    if status == ANALYSIS_ACCESS_RESTRICTED:
        scope = ANALYSIS_SCOPE_UNAVAILABLE
    elif status == ANALYSIS_METADATA_ONLY:
        scope = ANALYSIS_SCOPE_METADATA
    elif status == ANALYSIS_PARTIAL and scope == ANALYSIS_SCOPE_METADATA:
        scope = ANALYSIS_SCOPE_PARTIAL
    require_timestamp = requires_timestamp_evidence(is_video, scope)
    evidence = _parse_evidence(data.get("evidence", data.get("evidence_spans")), require_timestamp=require_timestamp)
    (
        treatments,
        equipment_introduced,
        equipment_usage,
        care_methods,
        consultation_methods,
        reservation_methods,
        topics,
        dropped_unverified,
    ) = _filter_verified_claims(
        treatments=_text_list(data.get("treatments", data.get("procedures"))),
        equipment_introduced=_text_list(data.get("equipment_introduced", data.get("equipment"))),
        equipment_usage=_parse_equipment_usage(data.get("equipment_usage")),
        care_methods=_text_list(data.get("care_methods", data.get("treatment_methods"))),
        consultation_methods=_text_list(data.get("consultation_methods")),
        reservation_methods=_text_list(data.get("reservation_methods", data.get("booking_methods"))),
        topics=_text_list(data.get("topics")),
        evidence=evidence,
        require_timestamp=require_timestamp,
    )
    error_message = _text(data.get("error_message", data.get("error")))
    if dropped_unverified and not error_message:
        error_message = UNVERIFIED_CLAIMS_NOTICE
    return VideoAnalysis(
        material_url=material_url,
        analysis_status=status,
        analysis_scope=scope,
        summary=_text(data.get("summary")),
        treatments=treatments,
        equipment_introduced=equipment_introduced,
        equipment_usage=equipment_usage,
        care_methods=care_methods,
        consultation_methods=consultation_methods,
        reservation_methods=reservation_methods,
        topics=topics,
        evidence=evidence,
        error_message=error_message,
    )


def parse_video_analysis_response(response: str | dict[str, Any], material_url: str) -> VideoAnalysis:
    """Parse only explicit model fields; unavailable scopes never become invented facts."""

    safe_material_url = _safe_url(material_url)
    if safe_material_url is None:
        raise ProviderRequestError("영상 원본 URL 형식이 올바르지 않습니다.")
    try:
        return _analysis_from_mapping(_extract_json_object(response), safe_material_url)
    except ProviderRequestError:
        raise
    except (TypeError, ValueError, KeyError):
        raise ProviderRequestError("영상 분석 응답 형식이 올바르지 않습니다.") from None


def _parse_restrictions(data: dict[str, Any]) -> tuple[AccessRestriction, ...]:
    raw = data.get("restricted_platforms", data.get("access_restricted", []))
    if raw is None:
        return ()
    if not isinstance(raw, list):
        return ()
    restrictions: list[AccessRestriction] = []
    for item in raw:
        if isinstance(item, str) and _text(item):
            restrictions.append(AccessRestriction(_normalize_platform(item), "접근이 제한되었습니다."))
        elif isinstance(item, dict):
            platform = _normalize_platform(item.get("platform") or "공개 채널")
            reason = _text(item.get("reason") or item.get("message")) or "접근이 제한되었습니다."
            url = _safe_url(item.get("url")) or ""
            restrictions.append(AccessRestriction(platform, reason, url))
    return tuple(restrictions)


def _material_from_row(
    row: dict[str, Any],
    hospital_id: str,
    checked_at: date | datetime,
    *,
    fallback_channel_url: str = "",
) -> PublicMaterial:
    platform = _normalize_platform(row.get("platform")) or "공개 채널"
    url = _safe_url(row.get("url") or row.get("source_url"))
    if url is None or not _valid_material_url(platform, url):
        raise ValueError("공개 자료 URL이 허용된 형식이 아닙니다.")
    channel_url = _safe_url(row.get("channel_url") or row.get("source_channel_url") or fallback_channel_url)
    published_at = _parse_temporal(row.get("published_at", row.get("published")))
    row_checked_at = _parse_temporal(row.get("checked_at")) or checked_at
    is_video = bool(row.get("is_video")) or platform == "유튜브"
    analysis_data = row.get("video_analysis", row.get("analysis"))
    analysis = None
    if isinstance(analysis_data, dict):
        analysis = _analysis_from_mapping(analysis_data, url, is_video=is_video)
    elif isinstance(analysis_data, str) and analysis_data.strip():
        analysis = parse_video_analysis_response(analysis_data, url)

    raw_status = _text(row.get("status")).casefold()
    raw_collection_status = _text(row.get("collection_status")).casefold()
    collection_status = raw_collection_status or (
        raw_status if raw_status in {COLLECTION_AVAILABLE, COLLECTION_ACCESS_RESTRICTED, COLLECTION_FAILED} else ""
    )
    if collection_status not in {COLLECTION_AVAILABLE, COLLECTION_ACCESS_RESTRICTED, COLLECTION_FAILED}:
        collection_status = COLLECTION_AVAILABLE
    if analysis is None:
        explicit_status = _status(row.get("analysis_status")) if row.get("analysis_status") is not None else (
            _status(raw_status) if raw_status in {
                ANALYSIS_COMPLETED,
                ANALYSIS_METADATA_ONLY,
                ANALYSIS_PARTIAL,
                ANALYSIS_ACCESS_RESTRICTED,
                ANALYSIS_FAILED,
                ANALYSIS_NOT_REQUESTED,
            } else ""
        )
        explicit_scope = _scope(row.get("analysis_scope")) if row.get("analysis_scope") is not None else ""
        analysis_status = explicit_status or (ANALYSIS_NOT_REQUESTED if is_video else ANALYSIS_NOT_APPLICABLE)
        analysis_scope = explicit_scope or ANALYSIS_SCOPE_METADATA
        require_timestamp = requires_timestamp_evidence(is_video, analysis_scope)
        summary = _text(row.get("summary"))
        evidence = _parse_evidence(row.get("evidence", row.get("evidence_spans")), require_timestamp=require_timestamp)
        (
            treatments,
            equipment_introduced,
            equipment_usage,
            care_methods,
            consultation_methods,
            reservation_methods,
            topics,
            dropped_unverified,
        ) = _filter_verified_claims(
            treatments=_text_list(row.get("treatments", row.get("procedures"))),
            equipment_introduced=_text_list(row.get("equipment_introduced", row.get("equipment"))),
            equipment_usage=_parse_equipment_usage(row.get("equipment_usage")),
            care_methods=_text_list(row.get("care_methods", row.get("treatment_methods"))),
            consultation_methods=_text_list(row.get("consultation_methods")),
            reservation_methods=_text_list(row.get("reservation_methods", row.get("booking_methods"))),
            topics=_text_list(row.get("topics")),
            evidence=evidence,
            require_timestamp=require_timestamp,
        )
        analysis_error = _text(row.get("analysis_error"))
        if dropped_unverified and not analysis_error:
            analysis_error = UNVERIFIED_CLAIMS_NOTICE
    else:
        analysis_status = analysis.analysis_status
        analysis_scope = analysis.analysis_scope
        summary = analysis.summary or _text(row.get("summary"))
        treatments = analysis.treatments
        equipment_introduced = analysis.equipment_introduced
        equipment_usage = analysis.equipment_usage
        care_methods = analysis.care_methods
        consultation_methods = analysis.consultation_methods
        reservation_methods = analysis.reservation_methods
        topics = analysis.topics
        evidence = analysis.evidence
        analysis_error = analysis.error_message
    if collection_status == COLLECTION_ACCESS_RESTRICTED and analysis_status == ANALYSIS_NOT_REQUESTED:
        analysis_status = ANALYSIS_ACCESS_RESTRICTED
        analysis_scope = ANALYSIS_SCOPE_UNAVAILABLE
    return PublicMaterial(
        hospital_id=hospital_id,
        platform=platform,
        title=_text(row.get("title") or row.get("name")) or "제목 미입력",
        url=url,
        description=_text(row.get("description")),
        published_at=published_at,
        checked_at=row_checked_at,
        channel_url=channel_url,
        collection_status=collection_status,
        analysis_status=analysis_status,
        analysis_scope=analysis_scope,
        summary=summary,
        treatments=treatments,
        equipment_introduced=equipment_introduced,
        equipment_usage=equipment_usage,
        care_methods=care_methods,
        consultation_methods=consultation_methods,
        reservation_methods=reservation_methods,
        topics=topics,
        evidence=evidence,
        analysis_error=analysis_error,
    )


def parse_public_material_response(
    response: str | dict[str, Any],
    hospital_id: str,
    *,
    checked_at: date | datetime | None = None,
) -> tuple[list[PublicMaterial], tuple[AccessRestriction, ...], int]:
    """Parse all public materials without filtering by product names."""

    data = _extract_json_object(response)
    check_time = checked_at or datetime.now(timezone.utc)
    raw_materials = data.get("materials")
    if raw_materials is None:
        # The #106 response shape is retained as an input-compatible fallback.
        raw_materials = data.get("posts", [])
    if not isinstance(raw_materials, list):
        raise ProviderRequestError("공개 자료 목록이 배열이 아닙니다.")
    materials: list[PublicMaterial] = []
    discarded = 0
    for row in raw_materials:
        try:
            if not isinstance(row, dict):
                raise TypeError
            materials.append(_material_from_row(row, hospital_id, check_time))
        except (TypeError, ValueError, KeyError, OverflowError, ProviderRequestError):
            discarded += 1
    return materials, _parse_restrictions(data), discarded


def apply_video_analysis(material: PublicMaterial, analysis: VideoAnalysis) -> PublicMaterial:
    if analysis.material_url != material.url:
        raise ValueError("영상 분석 결과의 원본 URL이 자료와 일치하지 않습니다.")
    return PublicMaterial(
        hospital_id=material.hospital_id,
        platform=material.platform,
        title=material.title,
        url=material.url,
        description=material.description,
        published_at=material.published_at,
        checked_at=material.checked_at,
        channel_url=material.channel_url,
        collection_status=material.collection_status,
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


def analysis_status_label(status: str) -> str:
    return ANALYSIS_STATUS_LABELS.get(status, status)


def analysis_scope_label(scope: str) -> str:
    return ANALYSIS_SCOPE_LABELS.get(scope, scope)
