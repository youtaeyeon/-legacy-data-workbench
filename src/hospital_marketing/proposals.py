from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from .domain import AnalysisEvidence, Channel, ContentItem, Hospital, HospitalReview, PublicMaterial
from .outputs.scripts import NOTICE as COPYRIGHT_NOTICE
from .public_content import (
    _normalize_platform,
    requires_timestamp_evidence,
    verified_claims,
    verified_equipment_usage,
    verified_evidence_entries,
)
from .repository import Repository


REVIEW_STATUS_LABELS: dict[str, str] = {
    "not_started": "미검토",
    "in_review": "검토 중",
    "approved": "검토 완료",
}

PROPOSAL_NOTICE = (
    "본 문서는 내부 검토 결과를 바탕으로 생성된 편집 가능한 병원 마케팅 제안서 초안입니다. "
    "[공개 자료 확인 사실]은 출처 링크가 확인된 공개 정보만 기록하며, "
    "[대행사 제안]은 담당자 검토와 확정을 거쳐 조정해야 하는 제안 항목입니다."
)

_CORE_CHANNELS: tuple[str, ...] = ("홈페이지", "유튜브", "인스타그램", "스레드", "네이버 블로그")

_CHANNEL_PROPOSAL_GUIDES: dict[str, str] = {
    "홈페이지": "신규 방문자가 치료 분야·의료진·상담/예약 동선을 1분 안에 파악할 수 있도록 핵심 안내 페이지와 예약 CTA를 정비합니다.",
    "유튜브": "신뢰 형성이 중요한 시술·진료 과정을 원장님·의료진 Q&A와 숏폼 요약으로 재구성하고, 설명란에 상담·예약 링크를 통일합니다.",
    "인스타그램": "진료 현장·자주 묻는 질문·시술 전후 주의사항을 카드뉴스와 릴스로 주 2~3회 운영하고 프로필 링크로 상담 동선을 연결합니다.",
    "스레드": "원내 소식, 진료 철학, 환자 질문에 대한 짧은 텍스트 답변으로 일상 접점과 브랜드 친밀도를 높입니다.",
    "네이버 블로그": "지역·진료 키워드 기반 정보형 칼럼을 주 1~2건 발행해 검색 유입 환자의 궁금증을 해소하고 예약 페이지로 연결합니다.",
    "카카오톡 채널": "예약·상담 문의 자동응답과 내원 전 안내 메시지를 정리해 이탈 문의를 줄입니다.",
    "페이스북": "홈페이지·유튜브 핵심 안내 콘텐츠를 요약 배포해 지역 타깃 도달을 보조합니다.",
    "틱톡": "짧은 시술 상식·Q&A 숏폼으로 신규 잠재 환자 접점을 테스트합니다.",
}


@dataclass(frozen=True)
class ProposalSource:
    label: str
    url: str
    platform: str
    detail: str = ""
    timestamp_label: str = ""


@dataclass(frozen=True)
class ProposalFact:
    category: str
    text: str
    source_url: str
    source_label: str
    timestamp_label: str = ""


@dataclass(frozen=True)
class ChannelDirection:
    platform: str
    channel_name: str
    channel_url: str | None
    current_fact: str
    agency_proposal: str
    is_existing: bool = True


@dataclass(frozen=True)
class ContentIdea:
    title: str
    platform: str
    format_type: str
    target_audience: str
    proposal_summary: str
    reference_urls: tuple[str, ...] = ()


@dataclass(frozen=True)
class WeeklyPlanItem:
    week: str
    focus: str
    tasks: tuple[str, ...]
    deliverable: str


@dataclass(frozen=True)
class ProposalDraft:
    hospital_id: str
    hospital_name: str
    region: str
    address: str
    review_status: str
    review_status_label: str
    review_summary: str
    planning_memo: str
    excluded_channel_urls: tuple[str, ...]
    active_channels: tuple[Channel, ...]
    verified_facts: tuple[ProposalFact, ...]
    opportunity_facts: tuple[ProposalFact, ...]
    marketing_opportunities: tuple[str, ...]
    channel_directions: tuple[ChannelDirection, ...]
    content_ideas: tuple[ContentIdea, ...]
    first_month_plan: tuple[WeeklyPlanItem, ...]
    sources: tuple[ProposalSource, ...]
    generated_on: date
    markdown: str


@dataclass(frozen=True)
class SavedProposalFiles:
    markdown_path: Path
    docx_path: Path | None = None


def review_status_label(status: str | None) -> str:
    return REVIEW_STATUS_LABELS.get(str(status or ""), "미검토")


def safe_proposal_stem(hospital_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(hospital_id or "").strip()).strip("_")
    return cleaned or "hospital"


def _safe_url(value: str | None) -> str | None:
    if not value:
        return None
    raw = value.strip()
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or any(ch in raw for ch in "\r\n\t"):
        return None
    return raw


def _normalize_url_key(value: str | None) -> tuple[str, str, str] | None:
    url = _safe_url(value)
    if url is None:
        return None
    parsed = urlsplit(url)
    host = (parsed.hostname or "").casefold()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path.rstrip("/")
    query = parsed.query
    return host, path, query


def _single_url_matches_excluded(candidate_url: str | None, excluded_keys: list[tuple[str, str, str]]) -> bool:
    key = _normalize_url_key(candidate_url)
    if key is None:
        return False
    cand_host, cand_path, cand_query = key
    for ex_host, ex_path, ex_query in excluded_keys:
        if cand_host != ex_host:
            continue
        if ex_query:
            if cand_path == ex_path and cand_query == ex_query:
                return True
        else:
            if not ex_path:
                return True
            if cand_path == ex_path or cand_path.startswith(ex_path + "/"):
                return True
    return False


def _url_matches_excluded(
    url: str | None,
    excluded_urls: Sequence[str],
    *,
    channel_url: str | None = None,
) -> bool:
    excluded_keys = [key for item in excluded_urls if (key := _normalize_url_key(item)) is not None]
    if not excluded_keys:
        return False
    return _single_url_matches_excluded(url, excluded_keys) or _single_url_matches_excluded(channel_url, excluded_keys)


def _format_seconds(value: float | None) -> str:
    if value is None:
        return ""
    total = max(0, int(value))
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"


def _timestamp_url(value: str, start_seconds: float | None) -> str:
    url = _safe_url(value)
    if url is None:
        return ""
    if start_seconds is None:
        return url
    parsed = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "t"]
    query.append(("t", f"{max(0, int(start_seconds))}s"))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def _timestamp_label(evidence: AnalysisEvidence) -> str:
    if evidence.start_seconds is None:
        return ""
    label = _format_seconds(evidence.start_seconds)
    if evidence.end_seconds is not None:
        label += f"–{_format_seconds(evidence.end_seconds)}"
    return label


def _evidence_for_claim(
    claim_value: str,
    field_name: str,
    evidence_entries: Sequence[AnalysisEvidence],
    fallback_url: str,
) -> tuple[str, str]:
    target = "".join(ch for ch in claim_value.casefold() if ch.isalnum())
    matching = [item for item in evidence_entries if _safe_url(item.source_url)]
    for item in matching:
        item_claim = "".join(ch for ch in item.claim.casefold() if ch.isalnum())
        if target and item_claim == target:
            ts_label = _timestamp_label(item)
            return _timestamp_url(item.source_url, item.start_seconds), ts_label
    field_aliases = {
        "treatments": {"treatment", "treatments", "procedure", "procedures", "치료", "시술", "치료·시술"},
        "equipment_introduced": {"equipment_introduced", "equipment", "device", "devices", "장비", "공개 소개 장비"},
        "equipment_usage": {"equipment_usage", "usage", "usage_frequency", "사용 빈도", "실제 사용 빈도"},
        "care_methods": {"care_method", "care_methods", "treatment_method", "treatment_methods", "진료", "진료 방식"},
        "consultation_methods": {"consultation_method", "consultation_methods", "consultation", "상담", "상담 방식"},
        "reservation_methods": {"reservation_method", "reservation_methods", "reservation", "booking", "booking_methods", "예약", "예약 방식"},
        "topics": {"topic", "topics", "content_topic", "content_topics", "주제", "콘텐츠 주제"},
    }.get(field_name, set())
    for item in matching:
        if item.category.strip().casefold().replace(" ", "_") in field_aliases:
            ts_label = _timestamp_label(item)
            return _timestamp_url(item.source_url, item.start_seconds), ts_label
    return fallback_url, ""


def _clean_text(value: str) -> str:
    return " ".join(str(value or "").split())


def _memo_lines(memo: str) -> list[str]:
    lines: list[str] = []
    for raw in str(memo or "").splitlines():
        cleaned = raw.strip().lstrip("-*•").strip()
        if cleaned:
            lines.append(cleaned)
    return lines


def _extract_ai_json(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return None
    payload = raw.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)\s*(?:```|$)", payload, re.DOTALL | re.IGNORECASE)
    if fenced:
        payload = fenced.group(1)
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _contains_excluded_reference(text: str, excluded_urls: Sequence[str], excluded_channel_names: Sequence[str]) -> bool:
    lowered = text.casefold()
    for url in excluded_urls:
        clean = _safe_url(url)
        if not clean:
            continue
        if clean.casefold() in lowered:
            return True
        parsed = urlsplit(clean)
        host = (parsed.hostname or "").casefold().removeprefix("www.")
        path = parsed.path.rstrip("/").casefold()
        if host and path and f"{host}{path}" in lowered:
            return True
    for name in excluded_channel_names:
        clean_name = name.strip().casefold()
        if len(clean_name) >= 3 and clean_name in lowered:
            return True
    return False


def _filter_hospital_data(
    channels: Sequence[Channel],
    pending_candidates: Sequence[dict[str, Any]],
    public_materials: Sequence[PublicMaterial],
    contents: Sequence[ContentItem],
    excluded_urls: Sequence[str],
) -> tuple[
    list[Channel],
    list[Channel],
    list[tuple[PublicMaterial, dict[str, tuple[Any, ...]], tuple[AnalysisEvidence, ...]]],
    list[ContentItem],
]:
    active_channels: list[Channel] = []
    excluded_channel_records: list[Channel] = []
    excluded_platforms: set[str] = set()
    active_platforms: set[str] = set()

    for channel in channels:
        safe = _safe_url(channel.url)
        if not safe:
            continue
        if _url_matches_excluded(safe, excluded_urls):
            excluded_channel_records.append(channel)
            excluded_platforms.add(_normalize_platform(channel.platform))
        else:
            active_channels.append(replace(channel, url=safe))
            active_platforms.add(_normalize_platform(channel.platform))

    for candidate in pending_candidates:
        safe = _safe_url(str(candidate.get("url") or ""))
        if not safe:
            continue
        platform = str(candidate.get("platform") or "")
        if _url_matches_excluded(safe, excluded_urls):
            excluded_channel_records.append(
                Channel(str(candidate.get("hospital_id") or ""), platform, str(candidate.get("channel_name") or ""), safe)
            )
            excluded_platforms.add(_normalize_platform(platform))
        else:
            active_platforms.add(_normalize_platform(platform))

    fully_excluded_platforms = excluded_platforms - active_platforms

    filtered_materials: list[tuple[PublicMaterial, dict[str, tuple[Any, ...]], tuple[AnalysisEvidence, ...]]] = []
    for material in public_materials:
        safe_url = _safe_url(material.url)
        if not safe_url:
            continue
        if _url_matches_excluded(safe_url, excluded_urls, channel_url=material.channel_url):
            continue
        if not material.channel_url and _normalize_platform(material.platform) in fully_excluded_platforms:
            continue
        filtered_evidence = tuple(
            ev
            for ev in material.evidence
            if _safe_url(ev.source_url) and not _url_matches_excluded(ev.source_url, excluded_urls)
        )
        require_timestamp = requires_timestamp_evidence(material.is_video, material.analysis_scope)
        verified_fields: dict[str, tuple[Any, ...]] = {
            field_name: verified_claims(
                values,
                field_name,
                filtered_evidence,
                require_timestamp=require_timestamp,
            )
            for field_name, values in (
                ("treatments", material.treatments),
                ("equipment_introduced", material.equipment_introduced),
                ("care_methods", material.care_methods),
                ("consultation_methods", material.consultation_methods),
                ("reservation_methods", material.reservation_methods),
                ("topics", material.topics),
            )
        }
        verified_usage = verified_equipment_usage(
            material.equipment_usage,
            filtered_evidence,
            require_timestamp=require_timestamp,
        )
        verified_fields["equipment_usage"] = verified_usage
        verified_evidence = verified_evidence_entries(
            filtered_evidence,
            verified_fields,
            require_timestamp=require_timestamp,
        )
        filtered_materials.append((replace(material, url=safe_url), verified_fields, verified_evidence))

    filtered_contents: list[ContentItem] = []
    for item in contents:
        safe_url = _safe_url(item.url)
        if not safe_url:
            continue
        if _url_matches_excluded(safe_url, excluded_urls):
            continue
        if _normalize_platform(item.platform) in fully_excluded_platforms:
            continue
        filtered_contents.append(replace(item, url=safe_url))

    return active_channels, excluded_channel_records, filtered_materials, filtered_contents


def build_hospital_proposal_draft(
    repository: Repository,
    hospital_id: str,
    *,
    review: HospitalReview | None = None,
    provider: object | None = None,
    generated_on: date | None = None,
) -> ProposalDraft:
    """Build an editable, evidence-grounded hospital marketing proposal draft."""

    hospital = repository.get_hospital(hospital_id)
    if hospital is None:
        raise ValueError(f"병원을 찾을 수 없습니다: {hospital_id}")

    effective_review = review if review is not None else repository.get_hospital_review(hospital_id)
    excluded_urls = tuple(
        dict.fromkeys(
            url
            for raw in effective_review.excluded_channels
            if (url := _safe_url(raw)) is not None
        )
    )
    channels = repository.list_channels(hospital_id)
    pending_candidates = [dict(row) for row in repository.list_channel_candidates(hospital_id, "pending")]
    public_materials = repository.list_public_materials(hospital_id)
    contents = repository.list_contents(hospital_id)

    active_channels, excluded_channel_records, filtered_materials, filtered_contents = _filter_hospital_data(
        channels,
        pending_candidates,
        public_materials,
        contents,
        excluded_urls,
    )

    sources_by_url: dict[str, ProposalSource] = {}

    def register_source(label: str, url: str, platform: str, detail: str = "", ts_label: str = "") -> None:
        safe = _safe_url(url)
        if not safe or _url_matches_excluded(safe, excluded_urls):
            return
        if safe not in sources_by_url:
            sources_by_url[safe] = ProposalSource(
                label=label,
                url=safe,
                platform=platform,
                detail=detail,
                timestamp_label=ts_label,
            )

    verified_facts: list[ProposalFact] = []
    for channel in active_channels:
        platform = _normalize_platform(channel.platform)
        label = f"{platform} · {channel.channel_name}"
        verified_facts.append(
            ProposalFact(
                category="공식 채널",
                text=f"{platform} 공식 채널 운영 확인 ({channel.channel_name})",
                source_url=channel.url,
                source_label=label,
            )
        )
        register_source(label, channel.url, platform, "검토 통과 공식 채널")

    all_treatments: list[tuple[str, str, str, str]] = []
    all_equipment: list[tuple[str, str, str, str]] = []
    all_usage: list[tuple[str, str, str, str]] = []
    all_care: list[tuple[str, str, str, str]] = []
    all_consultation: list[tuple[str, str, str, str]] = []
    all_reservation: list[tuple[str, str, str, str]] = []
    all_topics: list[tuple[str, str, str, str]] = []

    field_buckets: dict[str, tuple[str, list[tuple[str, str, str, str]]]] = {
        "treatments": ("주요 치료·시술", all_treatments),
        "equipment_introduced": ("공개 소개 장비", all_equipment),
        "care_methods": ("진료 방식", all_care),
        "consultation_methods": ("상담 방식", all_consultation),
        "reservation_methods": ("예약 방식", all_reservation),
        "topics": ("콘텐츠 주제", all_topics),
    }

    seen_fact_keys: set[tuple[str, str, str]] = set()
    for material, verified_fields, verified_evidence in filtered_materials:
        platform = _normalize_platform(material.platform)
        register_source(
            f"{platform} · {material.title}",
            material.url,
            platform,
            material.summary or material.description or "공개 자료",
        )
        if material.summary:
            fact_key = ("공개 자료 요약", material.summary, material.url)
            if fact_key not in seen_fact_keys:
                seen_fact_keys.add(fact_key)
                verified_facts.append(
                    ProposalFact(
                        category="공개 자료 요약",
                        text=f"{platform} 공개 자료 '{material.title}': {material.summary}",
                        source_url=material.url,
                        source_label=f"{platform} · {material.title}",
                    )
                )
        for field_name, (category_label, bucket) in field_buckets.items():
            for value in verified_fields.get(field_name, ()):
                text_value = str(value)
                source_url, ts_label = _evidence_for_claim(text_value, field_name, verified_evidence, material.url)
                if _url_matches_excluded(source_url, excluded_urls):
                    continue
                fact_key = (category_label, text_value, source_url)
                if fact_key in seen_fact_keys:
                    continue
                seen_fact_keys.add(fact_key)
                source_label = f"{platform} · {material.title}"
                verified_facts.append(
                    ProposalFact(
                        category=category_label,
                        text=f"{category_label}: {text_value}",
                        source_url=source_url,
                        source_label=source_label,
                        timestamp_label=ts_label,
                    )
                )
                bucket.append((text_value, source_url, source_label, ts_label))
                register_source(source_label, source_url, platform, f"{category_label}: {text_value}", ts_label)

        for usage in verified_fields.get("equipment_usage", ()):
            usage_text = f"{usage.equipment_name} ({usage.usage_frequency})"
            source_url, ts_label = _evidence_for_claim(
                usage.equipment_name, "equipment_usage", verified_evidence, material.url
            )
            if _url_matches_excluded(source_url, excluded_urls):
                continue
            fact_key = ("장비 사용 관찰", usage_text, source_url)
            if fact_key in seen_fact_keys:
                continue
            seen_fact_keys.add(fact_key)
            source_label = f"{platform} · {material.title}"
            verified_facts.append(
                ProposalFact(
                    category="장비 사용 관찰",
                    text=f"장비 사용 관찰: {usage_text}",
                    source_url=source_url,
                    source_label=source_label,
                    timestamp_label=ts_label,
                )
            )
            all_usage.append((usage_text, source_url, source_label, ts_label))
            register_source(source_label, source_url, platform, usage.evidence or usage_text, ts_label)

    for content in filtered_contents:
        platform = _normalize_platform(content.platform)
        label = f"{platform} · {content.title}"
        fact_key = ("온라인 콘텐츠", content.title, content.url)
        if fact_key not in seen_fact_keys:
            seen_fact_keys.add(fact_key)
            published = f" ({content.published_at.isoformat()})" if content.published_at else ""
            verified_facts.append(
                ProposalFact(
                    category="온라인 콘텐츠",
                    text=f"기존 공개 콘텐츠 확인: {content.title}{published}",
                    source_url=content.url,
                    source_label=label,
                )
            )
            register_source(label, content.url, platform, content.description or "수집 콘텐츠")

    # Opportunity facts (only verified public facts with links)
    opportunity_facts: list[ProposalFact] = []
    active_platform_names = {_normalize_platform(ch.platform) for ch in active_channels}
    if active_channels:
        first_channel = active_channels[0]
        opportunity_facts.append(
            ProposalFact(
                category="채널 현황",
                text=(
                    f"검토 후 유효 공식 채널 {len(active_channels)}개 확인 "
                    f"({', '.join(dict.fromkeys(_normalize_platform(c.platform) for c in active_channels))})"
                ),
                source_url=first_channel.url,
                source_label=f"{_normalize_platform(first_channel.platform)} · {first_channel.channel_name}",
            )
        )
    if all_treatments:
        value, src_url, src_label, ts_label = all_treatments[0]
        names = ", ".join(dict.fromkeys(item[0] for item in all_treatments))
        opportunity_facts.append(
            ProposalFact(
                category="치료 강점 근거",
                text=f"공개 자료에서 확인된 주요 치료·시술: {names}",
                source_url=src_url,
                source_label=src_label,
                timestamp_label=ts_label,
            )
        )
    if all_equipment or all_usage:
        source_entry = all_equipment[0] if all_equipment else all_usage[0]
        names = ", ".join(dict.fromkeys([item[0] for item in all_equipment] + [item[0] for item in all_usage]))
        opportunity_facts.append(
            ProposalFact(
                category="장비 근거",
                text=f"공개 자료에서 확인된 장비·사용 관찰: {names}",
                source_url=source_entry[1],
                source_label=source_entry[2],
                timestamp_label=source_entry[3],
            )
        )
    if all_consultation or all_reservation:
        source_entry = all_reservation[0] if all_reservation else all_consultation[0]
        methods = ", ".join(dict.fromkeys([item[0] for item in all_consultation] + [item[0] for item in all_reservation]))
        opportunity_facts.append(
            ProposalFact(
                category="상담·예약 동선",
                text=f"공개 자료에서 확인된 상담·예약 방식: {methods}",
                source_url=source_entry[1],
                source_label=source_entry[2],
                timestamp_label=source_entry[3],
            )
        )

    memo_points = _memo_lines(effective_review.planning_memo)
    summary_text = _clean_text(effective_review.summary) or f"{hospital.hospital_name} 공개 채널 조사 및 내부 검토 결과"

    # Agency proposals: Marketing Opportunities
    missing_core_platforms = [
        platform
        for platform in _CORE_CHANNELS
        if platform not in active_platform_names
    ]
    marketing_opportunities: list[str] = []
    if all_treatments or all_equipment:
        highlights = ", ".join(dict.fromkeys([t[0] for t in all_treatments[:2]] + [e[0] for e in all_equipment[:2]]))
        marketing_opportunities.append(
            f"공개 자료로 확인된 '{highlights}' 강점을 환자 눈높이 Q&A와 사례 중심 시리즈로 구조화해 검색·SNS 전환율을 높일 수 있습니다."
        )
    else:
        marketing_opportunities.append(
            "공개 자료에 드러난 핵심 진료·차별화 메시지가 제한적이므로, 원내 대표 진료 분야와 환자 FAQ를 정리해 기본 브랜드 메시지를 구축할 기회가 큽니다."
        )
    if all_consultation or all_reservation:
        methods = ", ".join(dict.fromkeys([c[0] for c in all_consultation[:2]] + [r[0] for r in all_reservation[:2]]))
        marketing_opportunities.append(
            f"이미 안내 중인 '{methods}' 동선을 모든 활성 채널 프로필·게시물 하단 CTA로 통일해 콘텐츠 조회가 실제 문의로 이어지게 개선할 수 있습니다."
        )
    else:
        marketing_opportunities.append(
            "공개 채널에서 상담·예약 안내가 뚜렷하게 확인되지 않으므로, 프로필·고정 게시물·영상 설명란에 표준 상담·예약 링크를 우선 배치하는 것이 효과적입니다."
        )
    if missing_core_platforms:
        marketing_opportunities.append(
            f"현재 확인된 활성 채널 외에 {', '.join(missing_core_platforms[:3])} 영역은 미확인·보강 여지가 있어 우선순위에 따라 단계적으로 확장할 수 있습니다."
        )
    for point in memo_points[:3]:
        marketing_opportunities.append(f"담당자 기획 메모 반영 기회: {point}를 핵심 제안 축으로 삼아 맞춤 캠페인 메시지로 구체화합니다.")

    # Agency proposals: Channel-by-channel operating directions (ONLY non-excluded channels + optional new platform suggestions)
    channel_directions: list[ChannelDirection] = []
    for channel in active_channels:
        platform = _normalize_platform(channel.platform)
        platform_materials = [m for m, _, _ in filtered_materials if _normalize_platform(m.platform) == platform]
        platform_contents = [c for c in filtered_contents if _normalize_platform(c.platform) == platform]
        if platform_materials:
            current_fact = (
                f"공식 채널({channel.channel_name}) 및 공개 자료 {len(platform_materials)}건 확인"
            )
        elif platform_contents:
            current_fact = (
                f"공식 채널({channel.channel_name}) 및 온라인 콘텐츠 {len(platform_contents)}건 확인"
            )
        else:
            current_fact = f"공식 채널({channel.channel_name}) 운영 확인 (상세 공개 게시물 추가 확인 필요)"
        guide = _CHANNEL_PROPOSAL_GUIDES.get(
            platform,
            "병원 핵심 진료 안내와 상담·예약 동선을 일관된 톤으로 정리하고 정기 발행 캘린더를 운영합니다.",
        )
        if memo_points:
            guide = f"{guide} 내부 메모('{memo_points[0]}')에 맞춘 고정 코너를 우선 배치합니다."
        channel_directions.append(
            ChannelDirection(
                platform=platform,
                channel_name=channel.channel_name,
                channel_url=channel.url,
                current_fact=current_fact,
                agency_proposal=guide,
                is_existing=True,
            )
        )

    excluded_platforms_all = {_normalize_platform(c.platform) for c in excluded_channel_records}
    for platform in missing_core_platforms[:2]:
        # Never re-suggest a platform whose channel the reviewer explicitly excluded unless they have another active one.
        if platform in excluded_platforms_all:
            continue
        channel_directions.append(
            ChannelDirection(
                platform=platform,
                channel_name="신규 검토 후보",
                channel_url=None,
                current_fact="검토 기준 활성 공식 채널 미확인",
                agency_proposal=f"보강 검토 제안: {_CHANNEL_PROPOSAL_GUIDES.get(platform, '신규 채널 개설 타당성을 검토합니다.')}",
                is_existing=False,
            )
        )

    # Agency proposals: Content Ideas
    content_ideas: list[ContentIdea] = []
    primary_platforms = list(dict.fromkeys(_normalize_platform(c.platform) for c in active_channels)) or ["홈페이지", "인스타그램"]
    if all_treatments:
        treatment_name, src_url, _, _ = all_treatments[0]
        content_ideas.append(
            ContentIdea(
                title=f"{hospital.hospital_name} '{treatment_name}' 핵심 Q&A 5선",
                platform=primary_platforms[0],
                format_type="숏폼 영상 / 카드뉴스",
                target_audience="시술 전 궁금증이 많은 신규 내원 검토 환자",
                proposal_summary=f"공개 자료에서 확인된 {treatment_name} 정보를 바탕으로 시술 과정·회복·주의사항을 알기 쉽게 정리합니다.",
                reference_urls=(src_url,),
            )
        )
    if all_equipment or all_usage:
        entry = all_equipment[0] if all_equipment else all_usage[0]
        content_ideas.append(
            ContentIdea(
                title=f"진료실 장비 가이드: {entry[0]}는 어떤 경우에 쓰이나요?",
                platform="유튜브" if "유튜브" in primary_platforms else primary_platforms[0],
                format_type="원장님 해설 영상 + 요약 카드",
                target_audience="장비·진료 신뢰도를 중시하는 환자",
                proposal_summary=f"확인된 장비({entry[0]})의 역할을 과장 없이 설명하고, 상담 시 확인하면 좋은 포인트를 안내합니다.",
                reference_urls=(entry[1],),
            )
        )
    if all_consultation or all_reservation:
        entry = all_reservation[0] if all_reservation else all_consultation[0]
        content_ideas.append(
            ContentIdea(
                title="처음 방문하는 분들을 위한 상담·예약 한눈에 보기",
                platform="인스타그램" if "인스타그램" in primary_platforms else primary_platforms[0],
                format_type="고정 릴스 / 하이라이트 / 안내 배너",
                target_audience="상담 문의 직전 단계의 지역 잠재 환자",
                proposal_summary=f"확인된 {entry[0]} 절차를 3단계로 시각화해 예약 장벽을 낮춥니다.",
                reference_urls=(entry[1],),
            )
        )
    if memo_points:
        ref_urls = (active_channels[0].url,) if active_channels else ()
        content_ideas.append(
            ContentIdea(
                title=f"기획 메모 특화 캠페인: {memo_points[0][:36]}",
                platform=primary_platforms[0],
                format_type="기획 시리즈(주간 연재)",
                target_audience="담당자 검토 메모에서 도출한 핵심 타깃 환자",
                proposal_summary=f"내부 기획 메모('{memo_points[0]}')를 반영해 병원만의 차별화 스토리를 4회 시리즈로 기획합니다.",
                reference_urls=ref_urls,
            )
        )
    if len(content_ideas) < 3:
        ref_urls = (active_channels[0].url,) if active_channels else ()
        region_hint = f"{hospital.region} " if hospital.region else ""
        content_ideas.append(
            ContentIdea(
                title=f"{region_hint}{hospital.hospital_name} 진료 철학 및 원내 공간 소개",
                platform=primary_platforms[0],
                format_type="브랜드 소개 카드뉴스 / 짧은 투어 영상",
                target_audience="지역 내 첫 방문을 고민하는 환자",
                proposal_summary="병원 요약과 원내 강점을 신뢰감 있게 전달해 초기 브랜드 인지도를 확보합니다.",
                reference_urls=ref_urls,
            )
        )

    # Agency proposals: First Month Execution Plan (Weeks 1-4)
    active_channel_summary = (
        ", ".join(dict.fromkeys(_normalize_platform(c.platform) for c in active_channels))
        if active_channels
        else "우선 개설/정비 대상 채널"
    )
    memo_kickoff = f"기획 메모('{memo_points[0]}') 기준 핵심 캠페인 우선순위 확정" if memo_points else "병원 핵심 진료 메시지 및 월간 목표 KPI 확정"
    first_month_plan: list[WeeklyPlanItem] = [
        WeeklyPlanItem(
            week="1주차",
            focus="현황 정렬 및 채널 기본 정비",
            tasks=(
                f"병원 담당자 킥오프 미팅 및 {memo_kickoff}",
                f"활성 채널({active_channel_summary}) 프로필·소개 문구·상담/예약 링크 통일",
                "기존 병원 영상·게시물 재활용 범위 및 사전 허락·출처 표기 가이드 합의",
            ),
            deliverable="월간 콘텐츠 캘린더 · 채널 프로필 정비안",
        ),
        WeeklyPlanItem(
            week="2주차",
            focus="핵심 신뢰 콘텐츠 제작 및 1차 발행",
            tasks=(
                "확인된 주요 치료·진료 안내 기반 핵심 FAQ/가이드 콘텐츠 1차 제작",
                "원내 촬영 또는 기존 자료(사전 허락 완료분) 기반 숏폼·카드뉴스 2건 발행",
                "상담·예약 전환 링크 클릭 측정 태그(UTM 등) 적용",
            ),
            deliverable="1차 발행 콘텐츠 2건 · 전환 링크 세팅 완료",
        ),
        WeeklyPlanItem(
            week="3주차",
            focus="채널별 확장 발행 및 반응 점검",
            tasks=(
                "채널별 운영 방향에 맞춘 정보형·신뢰형 콘텐츠 2~3건 순차 발행",
                "초기 2주 조회수·저장수·프로필 클릭·문의 유입 중간 점검",
                "반응이 높은 주제를 중심으로 4주차 후속 소재 보강",
            ),
            deliverable="중간 성과 요약 · 후속 콘텐츠 기획안",
        ),
        WeeklyPlanItem(
            week="4주차",
            focus="월간 성과 리뷰 및 2개월 차 고도화",
            tasks=(
                "1개월 채널별 도달·참여·상담/예약 전환 지표 종합 리포트 작성",
                "잘 반응한 포맷·주제 표준화 및 저효율 포맷 조정",
                "2개월 차 캠페인 주제 및 확장 채널 실행안 확정",
            ),
            deliverable="1개월 차 성과 리포트 · 2개월 차 실행 계획서",
        ),
    ]

    # Optional AI enrichment for ONLY agency-proposal sections (never overriding verified facts/sources)
    excluded_channel_names = [c.channel_name for c in excluded_channel_records]
    draft_fn = getattr(provider, "draft_marketing_proposal", None)
    if callable(draft_fn):
        ai_context = {
            "hospital_name": hospital.hospital_name,
            "region": hospital.region or "",
            "address": hospital.address or "",
            "review_summary": summary_text,
            "planning_memo": effective_review.planning_memo,
            "review_status": review_status_label(effective_review.review_status),
            "active_channels": [
                {"platform": _normalize_platform(c.platform), "channel_name": c.channel_name, "url": c.url}
                for c in active_channels
            ],
            "verified_facts": [
                {"category": f.category, "text": f.text, "source_url": f.source_url}
                for f in verified_facts[:20]
            ],
        }
        try:
            ai_payload = _extract_ai_json(draft_fn(ai_context))
        except Exception:
            ai_payload = None
        if ai_payload:
            ai_opps = ai_payload.get("marketing_opportunities")
            if isinstance(ai_opps, list):
                cleaned_opps = [
                    _clean_text(item)
                    for item in ai_opps
                    if isinstance(item, str)
                    and _clean_text(item)
                    and not _contains_excluded_reference(item, excluded_urls, excluded_channel_names)
                ]
                if cleaned_opps:
                    marketing_opportunities = cleaned_opps

            ai_ideas = ai_payload.get("content_ideas")
            if isinstance(ai_ideas, list):
                parsed_ideas: list[ContentIdea] = []
                allowed_urls = set(sources_by_url)
                for item in ai_ideas:
                    if not isinstance(item, dict):
                        continue
                    title = _clean_text(item.get("title", ""))
                    summary_line = _clean_text(item.get("proposal_summary", ""))
                    if not title or not summary_line:
                        continue
                    if _contains_excluded_reference(title + " " + summary_line, excluded_urls, excluded_channel_names):
                        continue
                    refs = tuple(
                        ref
                        for ref in (item.get("reference_urls") or [])
                        if isinstance(ref, str) and ref in allowed_urls
                    )
                    parsed_ideas.append(
                        ContentIdea(
                            title=title,
                            platform=_normalize_platform(item.get("platform")) or primary_platforms[0],
                            format_type=_clean_text(item.get("format_type", "")) or "콘텐츠 시리즈",
                            target_audience=_clean_text(item.get("target_audience", "")) or "잠재 내원 환자",
                            proposal_summary=summary_line,
                            reference_urls=refs,
                        )
                    )
                if parsed_ideas:
                    content_ideas = parsed_ideas

            ai_plan = ai_payload.get("first_month_plan")
            if isinstance(ai_plan, list):
                parsed_plan: list[WeeklyPlanItem] = []
                for item in ai_plan:
                    if not isinstance(item, dict):
                        continue
                    week = _clean_text(item.get("week", ""))
                    focus = _clean_text(item.get("focus", ""))
                    tasks_raw = item.get("tasks")
                    tasks = tuple(
                        _clean_text(t)
                        for t in (tasks_raw if isinstance(tasks_raw, list) else [])
                        if isinstance(t, str)
                        and _clean_text(t)
                        and not _contains_excluded_reference(t, excluded_urls, excluded_channel_names)
                    )
                    deliverable = _clean_text(item.get("deliverable", ""))
                    if week and focus and tasks and not _contains_excluded_reference(focus + " " + deliverable, excluded_urls, excluded_channel_names):
                        parsed_plan.append(WeeklyPlanItem(week, focus, tasks, deliverable or "주간 실행 산출물"))
                if parsed_plan:
                    first_month_plan = parsed_plan

    draft = ProposalDraft(
        hospital_id=hospital.hospital_id,
        hospital_name=hospital.hospital_name,
        region=hospital.region or "",
        address=hospital.address or "",
        review_status=effective_review.review_status,
        review_status_label=review_status_label(effective_review.review_status),
        review_summary=summary_text,
        planning_memo=effective_review.planning_memo.strip(),
        excluded_channel_urls=excluded_urls,
        active_channels=tuple(active_channels),
        verified_facts=tuple(verified_facts),
        opportunity_facts=tuple(opportunity_facts),
        marketing_opportunities=tuple(marketing_opportunities),
        channel_directions=tuple(channel_directions),
        content_ideas=tuple(content_ideas),
        first_month_plan=tuple(first_month_plan),
        sources=tuple(sources_by_url.values()),
        generated_on=generated_on or date.today(),
        markdown="",
    )
    return replace(draft, markdown=render_proposal_markdown(draft))


def _format_fact_line(fact: ProposalFact) -> str:
    ts_part = f" ({fact.timestamp_label})" if fact.timestamp_label else ""
    return f"- [사실] {fact.text} — 근거: [{fact.source_label}{ts_part}]({fact.source_url})"


def render_proposal_markdown(draft: ProposalDraft) -> str:
    location = " · ".join(part for part in (draft.region, draft.address) if part) or "지역·주소 정보 없음"
    lines: list[str] = [
        f"# {draft.hospital_name} 마케팅 제안서 초안",
        "",
        f"> {PROPOSAL_NOTICE}",
        "",
        f"- 병원명: {draft.hospital_name} (`{draft.hospital_id}`)",
        f"- 지역·주소: {location}",
        f"- 내부 검토 상태: {draft.review_status_label}",
        f"- 초안 작성일: {draft.generated_on.isoformat()}",
        f"- 반영된 활성 공식 채널 수: {len(draft.active_channels)}개",
        "",
        "## 1. 병원 현황",
        "",
        "### [공개 자료 확인 사실]",
        "",
    ]
    if draft.verified_facts:
        lines.extend(_format_fact_line(fact) for fact in draft.verified_facts)
    else:
        lines.append("- 현재 공개 자료에서 출처와 함께 확인된 항목이 없습니다. 추가 공개 채널·자료 확인 후 보강이 필요합니다.")

    lines.extend([
        "",
        "### [내부 검토 요약 및 메모]",
        "",
        f"- 검토한 병원 요약: {draft.review_summary or '입력된 병원 요약 없음'}",
        f"- 담당자 기획 메모: {draft.planning_memo or '입력된 기획 메모 없음'}",
        "",
        "## 2. 마케팅 기회",
        "",
        "### [공개 자료 확인 사실]",
        "",
    ])
    if draft.opportunity_facts:
        lines.extend(_format_fact_line(fact) for fact in draft.opportunity_facts)
    else:
        lines.append("- 현재 비교 기준이 될 공개 자료 사실이 부족해 초기 진단 단계로 분류됩니다.")

    lines.extend([
        "",
        "### [대행사 제안]",
        "",
    ])
    for item in draft.marketing_opportunities:
        lines.append(f"- [대행사 제안] {item}")

    lines.extend([
        "",
        "## 3. 채널별 운영 방향",
        "",
    ])
    if draft.channel_directions:
        for direction in draft.channel_directions:
            if direction.is_existing and direction.channel_url:
                lines.append(f"### {direction.platform} · {direction.channel_name}")
                lines.append("")
                lines.append(
                    f"- [공개 자료 확인 사실] {direction.current_fact} — 근거: "
                    f"[{direction.platform} · {direction.channel_name}]({direction.channel_url})"
                )
            else:
                lines.append(f"### {direction.platform} (신규 검토 제안)")
                lines.append("")
                lines.append(f"- [공개 자료 확인 사실] {direction.current_fact}")
            lines.append(f"- [대행사 제안] {direction.agency_proposal}")
            lines.append("")
    else:
        lines.extend([
            "- [공개 자료 확인 사실] 현재 반영할 활성 공식 채널이 없습니다.",
            "- [대행사 제안] 병원 대표 진료 분야에 맞는 핵심 채널(홈페이지·인스타그램·유튜브 등) 우선순위를 먼저 합의합니다.",
            "",
        ])

    lines.extend([
        "## 4. 콘텐츠 아이디어",
        "",
        "### [대행사 제안]",
        "",
    ])
    for index, idea in enumerate(draft.content_ideas, 1):
        lines.append(f"{index}. **[대행사 제안] {idea.title}**")
        lines.append(f"   - 추천 채널·형식: {idea.platform} · {idea.format_type}")
        lines.append(f"   - 타깃: {idea.target_audience}")
        lines.append(f"   - 기획 방향: {idea.proposal_summary}")
        if idea.reference_urls:
            refs = ", ".join(f"[근거 링크]({url})" for url in idea.reference_urls)
            lines.append(f"   - 참고한 공개 사실 출처: {refs}")

    lines.extend([
        "",
        "## 5. 첫 달 실행 계획",
        "",
        "### [대행사 제안]",
        "",
        "| 주차 | 핵심 목표 | 주요 실행 과제 | 산출물 |",
        "| --- | --- | --- | --- |",
    ])
    for plan in draft.first_month_plan:
        tasks_joined = " / ".join(plan.tasks).replace("|", "\\|")
        lines.append(
            f"| {plan.week} | {plan.focus.replace('|', '\\|')} | {tasks_joined} | {plan.deliverable.replace('|', '\\|')} |"
        )

    lines.extend([
        "",
        "## 6. 참고 출처 (공개 자료 근거 목록)",
        "",
    ])
    if draft.sources:
        for index, source in enumerate(draft.sources, 1):
            ts_part = f" · {source.timestamp_label}" if source.timestamp_label else ""
            detail_part = f" — {source.detail}" if source.detail else ""
            lines.append(f"{index}. [{source.label}{ts_part}]({source.url}){detail_part}")
    else:
        lines.append("- 참고할 공개 자료 출처가 없습니다.")

    lines.extend([
        "",
        f"> {COPYRIGHT_NOTICE}",
    ])
    return "\n".join(lines) + "\n"


_LINK_PATTERN = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_BOLD_PATTERN = re.compile(r"\*\*([^*]+)\*\*")


def _add_hyperlink(paragraph, label: str, url: str) -> None:
    part = paragraph.part
    r_id = part.relate_to(url, RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), r_id)
    run = OxmlElement("w:r")
    r_pr = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "245C9E")
    underline = OxmlElement("w:u")
    underline.set(qn("w:val"), "single")
    r_pr.append(color)
    r_pr.append(underline)
    run.append(r_pr)
    text_element = OxmlElement("w:t")
    text_element.text = f"{label} ({url})"
    run.append(text_element)
    hyperlink.append(run)
    paragraph._p.append(hyperlink)


def _add_formatted_runs(paragraph, text: str) -> None:
    cursor = 0
    for match in _LINK_PATTERN.finditer(text):
        before = text[cursor:match.start()]
        if before:
            _add_bold_runs(paragraph, before)
        _add_hyperlink(paragraph, match.group(1), match.group(2))
        cursor = match.end()
    tail = text[cursor:]
    if tail:
        _add_bold_runs(paragraph, tail)


def _add_bold_runs(paragraph, text: str) -> None:
    cursor = 0
    for match in _BOLD_PATTERN.finditer(text):
        before = text[cursor:match.start()]
        if before:
            paragraph.add_run(before)
        run = paragraph.add_run(match.group(1))
        run.bold = True
        cursor = match.end()
    tail = text[cursor:]
    if tail:
        paragraph.add_run(tail)


def _parse_table_row(line: str) -> list[str]:
    stripped = line.strip().strip("|")
    return [cell.strip().replace("\\|", "|") for cell in stripped.split("|")]


def _is_table_separator(line: str) -> bool:
    cells = _parse_table_row(line)
    return bool(cells) and all(bool(re.fullmatch(r":?-{3,}:?", cell)) for cell in cells)


def write_proposal_docx(markdown_text: str, output_path: Path) -> Path:
    """Write an editable Word (.docx) proposal preserving headings, tables, lists, and source links."""

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    document = Document()
    lines = markdown_text.splitlines()
    index = 0
    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()
        if not stripped:
            index += 1
            continue
        if stripped.startswith("|") and index + 1 < len(lines) and _is_table_separator(lines[index + 1]):
            headers = _parse_table_row(stripped)
            index += 2
            body_rows: list[list[str]] = []
            while index < len(lines) and lines[index].strip().startswith("|"):
                body_rows.append(_parse_table_row(lines[index]))
                index += 1
            table = document.add_table(rows=1 + len(body_rows), cols=len(headers))
            table.style = "Table Grid"
            for col_idx, header_text in enumerate(headers):
                cell_para = table.rows[0].cells[col_idx].paragraphs[0]
                run = cell_para.add_run(header_text)
                run.bold = True
            for row_idx, row_values in enumerate(body_rows, 1):
                for col_idx in range(len(headers)):
                    cell_text = row_values[col_idx] if col_idx < len(row_values) else ""
                    _add_formatted_runs(table.rows[row_idx].cells[col_idx].paragraphs[0], cell_text)
            continue
        if stripped.startswith("### "):
            document.add_heading(stripped[4:].strip(), level=3)
        elif stripped.startswith("## "):
            document.add_heading(stripped[3:].strip(), level=2)
        elif stripped.startswith("# "):
            document.add_heading(stripped[2:].strip(), level=1)
        elif stripped.startswith("> "):
            paragraph = document.add_paragraph()
            _add_formatted_runs(paragraph, stripped[2:].strip())
        elif re.match(r"^\s*[-*]\s+", raw):
            content = re.sub(r"^\s*[-*]\s+", "", raw).strip()
            paragraph = document.add_paragraph(style="List Bullet")
            _add_formatted_runs(paragraph, content)
        elif re.match(r"^\s*\d+\.\s+", raw):
            content = re.sub(r"^\s*\d+\.\s+", "", raw).strip()
            paragraph = document.add_paragraph(style="List Number")
            _add_formatted_runs(paragraph, content)
        else:
            paragraph = document.add_paragraph()
            _add_formatted_runs(paragraph, stripped)
        index += 1

    document.save(str(output_path))
    return output_path


def save_proposal_files(
    target_dir: Path,
    hospital_id: str,
    markdown_text: str,
    *,
    export_docx: bool = True,
) -> SavedProposalFiles:
    """Save editable proposal files (.md and optionally .docx) under target/proposals/."""

    proposals_dir = Path(target_dir) / "proposals"
    proposals_dir.mkdir(parents=True, exist_ok=True)
    stem = safe_proposal_stem(hospital_id)
    markdown_path = proposals_dir / f"{stem}_proposal.md"
    markdown_path.write_text(markdown_text, encoding="utf-8")
    docx_path: Path | None = None
    if export_docx:
        docx_path = write_proposal_docx(markdown_text, proposals_dir / f"{stem}_proposal.docx")
    return SavedProposalFiles(markdown_path=markdown_path, docx_path=docx_path)
