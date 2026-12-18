from __future__ import annotations

from html import escape
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..ai.base import AIProvider
from ..ai.mock import MockProvider
from ..domain import Channel, ContentItem, EquipmentDelivery, Hospital, HospitalInvestigation, MarketingMaterial, PublicMaterial
from ..public_content import (
    requires_timestamp_evidence,
    verified_claims,
    verified_equipment_usage,
    verified_evidence_entries,
)
from .scripts import NOTICE


def _text(value: object) -> str:
    return escape(str(value if value is not None else "정보 없음"), quote=False).replace("|", "\\|").replace("\n", " ")


def _safe_url(value: str) -> str | None:
    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or any(char in value for char in "\r\n\t"):
        return None
    return value.strip()


def _analysis_value(values: tuple[str, ...], *, verified: bool = True) -> str:
    if not values:
        return "확인된 항목 없음"
    if not verified:
        return "미확인 (근거 없음)"
    return ", ".join(_text(value) for value in values)


def _seconds(value: float | None) -> str:
    if value is None:
        return ""
    total = int(value)
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"


def _content_status(value: str | None) -> str:
    return "검토 필요" if value == "needs_review" else "수집됨"


def _timestamp_url(value: str, start_seconds: float | None) -> str | None:
    url = _safe_url(value)
    if url is None or start_seconds is None:
        return url
    parsed = urlsplit(url)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    query = [(key, item) for key, item in query if key != "t"]
    query.append(("t", f"{max(0, int(start_seconds))}s"))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def _public_material_lines(material: PublicMaterial) -> list[str]:
    url = _safe_url(material.url)
    title = f"[{_text(material.title)}]({url})" if url else _text(material.title)
    require_timestamp = requires_timestamp_evidence(material.is_video, material.analysis_scope)
    verified_fields = {
        field_name: verified_claims(
            values,
            field_name,
            material.evidence,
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
        material.evidence,
        require_timestamp=require_timestamp,
    )
    verified_evidence = verified_evidence_entries(
        material.evidence,
        {**verified_fields, "equipment_usage": verified_usage},
        require_timestamp=require_timestamp,
    )

    def analysis_line(label: str, values: tuple[str, ...], field_name: str) -> str:
        verified = verified_fields[field_name]
        if verified:
            return f"- {label}: {_analysis_value(verified)}"
        if values:
            return f"- {label}: 미확인 (근거 없음)"
        return f"- {label}: 확인된 항목 없음"

    lines = [
        f"### {title}",
        "",
        f"- 플랫폼: {_text(material.platform)}",
        f"- 게시일: {_text(material.published_at)}",
        f"- 확인일: {_text(material.checked_at)}",
        f"- 수집 상태: {_text(material.collection_status)}",
        f"- 영상 분석 범위: {_text(material.analysis_scope)} · {_text(material.analysis_status)}",
    ]
    if material.description:
        lines.append(f"- 설명: {_text(material.description)}")
    if material.summary:
        lines.extend([f"- 요약: {_text(material.summary)}"])
    for label, field_name, values in (
        ("주요 치료·시술", "treatments", material.treatments),
        ("공개 소개 장비", "equipment_introduced", material.equipment_introduced),
        ("진료 방식", "care_methods", material.care_methods),
        ("상담 방식", "consultation_methods", material.consultation_methods),
        ("예약 방식", "reservation_methods", material.reservation_methods),
        ("콘텐츠 주제", "topics", material.topics),
    ):
        lines.append(analysis_line(label, values, field_name))
    if verified_usage:
        lines.append("- 실제 사용 빈도 관찰:")
        lines.extend(
            f"  - {_text(item.equipment_name)}: {_text(item.usage_frequency)}"
            + (f" ({_text(item.evidence)})" if item.evidence else "")
            for item in verified_usage
        )
    elif material.equipment_usage:
        lines.append("- 실제 사용 빈도 관찰: 미확인 (근거 없음)")
    if material.analysis_error:
        lines.append(f"- 분석 안내: {_text(material.analysis_error)}")
    if verified_evidence:
        lines.append("- 근거:")
        for evidence in verified_evidence:
            evidence_url = _safe_url(evidence.source_url)
            if not evidence_url:
                continue
            source = f"[{_text(evidence.category)}]({evidence_url})"
            timestamp = ""
            if evidence.start_seconds is not None:
                timestamp_url = _timestamp_url(evidence_url, evidence.start_seconds)
                timestamp_label = _seconds(evidence.start_seconds)
                if evidence.end_seconds is not None:
                    timestamp_label += f"–{_seconds(evidence.end_seconds)}"
                timestamp = f" · [{timestamp_label}]({timestamp_url})"
            quote = f" · {_text(evidence.quote)}" if evidence.quote else ""
            lines.append(f"  - {source}{timestamp}{quote}")
    return lines


def _investigation_status_label(status: str) -> str:
    return {
        "not_requested": "조사 미실행",
        "pending": "조사 대기",
        "collecting": "수집 중",
        "completed": "조사 완료",
        "failed": "조사 실패",
        "cancelled": "조사 중단",
    }.get(status, status or "조사 대기")


def render_hospital_markdown(
    hospital: Hospital,
    deliveries: list[EquipmentDelivery],
    materials: list[MarketingMaterial],
    channels: list[Channel],
    contents: list[ContentItem],
    provider: AIProvider | None = None,
    *,
    scripts: list[dict] | None = None,
    channel_candidates: list[dict] | None = None,
    hospital_summary: str | None = None,
    public_materials: list[PublicMaterial] | None = None,
    collection_statuses: list[dict] | None = None,
    investigation: HospitalInvestigation | None = None,
) -> str:
    provider = provider or MockProvider()
    summary = hospital_summary if hospital_summary is not None else provider.summarize_hospital(hospital)
    content_items = list(contents)
    investigation_lines: list[str] = []
    if investigation is not None:
        investigation_lines.append(f"- 조사 상태: {_text(_investigation_status_label(investigation.status))}")
        if investigation.status == "failed" and investigation.error:
            investigation_lines.append(f"- 조사 오류: {_text(investigation.error)}")
    lines = [
        f"# {_text(hospital.hospital_name)}",
        "",
        f"> {_text(summary)}",
        "",
        "## 기본 정보",
        "",
        f"- 병원 ID: `{_text(hospital.hospital_id)}`",
        f"- 지역: {_text(hospital.region)}",
        *( [f"- 주소: {_text(hospital.address)}"] if hospital.address else [] ),
        f"- 계약일: {_text(hospital.contract_date)}",
        f"- 원본 업데이트: {_text(hospital.source_updated_at)}",
        *investigation_lines,
        "",
        "## 납품 장비",
        "",
    ]
    if deliveries:
        lines.extend(["| 장비 | 납품일 | 수량 |", "| --- | --- | ---: |"])
        lines.extend(f"| {_text(item.product_name)} | {_text(item.delivery_date)} | {item.quantity} |" for item in deliveries)
    else:
        lines.append("등록된 납품 장비가 없습니다.")
    lines.extend(["", "## 마케팅 물품", ""])
    if materials:
        lines.extend(["| 장비 | 물품 | 수량 | 상태 |", "| --- | --- | ---: | --- |"])
        lines.extend(f"| {_text(item.product_name)} | {_text(item.material_name)} | {item.quantity} | {_text(item.status)} |" for item in materials)
    else:
        lines.append("등록된 마케팅 물품이 없습니다.")
    lines.extend(["", "## 온라인 채널", ""])
    valid_channels = [channel for channel in channels if _safe_url(channel.url)]
    if valid_channels:
        lines.extend(f"- [{_text(channel.platform)} · {_text(channel.channel_name)}]({_safe_url(channel.url)})" for channel in valid_channels)
    else:
        lines.append("등록된 온라인 채널이 없습니다.")
    candidates = channel_candidates or []
    if candidates:
        lines.extend(["", "### 확인 필요", ""])
        lines.extend(f"- {_text(item['platform'])} · {_text(item['channel_name'])} · 신뢰도 {item['confidence']:.1f}"
                     for item in candidates if _safe_url(item['url']))
    lines.extend(["", "## 온라인 콘텐츠", ""])
    if content_items:
        for item in content_items:
            url = _safe_url(item.url)
            label = _text(item.title)
            linked_title = f"[{label}]({url})" if url else label
            status = _content_status(item.relevance_status)
            evidence = f" · {_text(item.evidence)}" if item.evidence else ""
            lines.append(
                f"- {linked_title} · {_text(item.platform)} · 게시일 {_text(item.published_at)} · "
                f"수집 상태 {status}{evidence}"
            )
    else:
        lines.append("수집된 온라인 콘텐츠가 없습니다.")
    lines.extend(["", "## 공개 채널 자료 분석", ""])
    public_items = public_materials or []
    if public_items:
        for index, material in enumerate(public_items):
            if index:
                lines.append("")
            lines.extend(_public_material_lines(material))
    else:
        lines.append("수집된 공개 채널 자료가 없습니다.")
    statuses = collection_statuses or []
    if statuses:
        lines.extend(["", "### 수집 상태", ""])
        for status in statuses:
            lines.append(
                f"- {_text(status['platform'])}: {_text(status['status'])}"
                + (f" · {_text(status['reason'])}" if status.get("reason") else "")
            )
    lines.extend(["", "## 스크립트", ""])
    if scripts:
        lines.extend(f"- [{_text(entry['title'])} · {_text(entry['usage_status'])}](../scripts/{entry['path']})" for entry in scripts)
    else:
        lines.append("등록된 콘텐츠 스크립트가 없습니다.")
    lines.extend(["", f"> {NOTICE}"])
    return "\n".join(lines) + "\n"
