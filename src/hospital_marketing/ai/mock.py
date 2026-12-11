import hashlib
import json
from collections.abc import Sequence

from ..domain import ContentItem, Hospital, PublicMaterial
from .base import RelevanceResult
from ..settings import DEFAULT_PRODUCTS


class MockProvider:
    """Deterministic offline provider for fictional assignment data."""

    def discover_channels(self, hospital: Hospital) -> str:
        location_parts = [part.strip() for part in (hospital.region, hospital.address) if part and part.strip()]
        location_text = " · ".join(location_parts)
        if location_parts:
            branch_hash = hashlib.sha256("|".join(location_parts).casefold().encode("utf-8")).hexdigest()[:6]
            slug = f"mock-hospital-{branch_hash}"
            label_prefix = f"{hospital.hospital_name} ({location_parts[0]})"
            location_evidence = f"주소·지역({location_text}) 및 대표번호 일치"
        else:
            slug = "mock-hospital"
            label_prefix = hospital.hospital_name
            location_evidence = "공식 사이트 주소·대표번호 일치(가상 목업)"
        return json.dumps({
            "status": "found",
            "message": "",
            "channels": [
                {
                    "platform": "홈페이지",
                    "channel_name": f"{label_prefix} 공식 홈페이지",
                    "url": f"https://{slug}.example.test",
                    "evidence": f"공식 홈페이지 하단 {location_evidence}",
                    "confidence": 0.95,
                    "uncertain": False,
                },
                {
                    "platform": "유튜브",
                    "channel_name": f"{label_prefix} 공식 유튜브",
                    "url": f"https://youtube.com/@{slug}",
                    "evidence": f"공식 홈페이지 SNS 링크 연결 · {location_evidence}",
                    "confidence": 0.88,
                    "uncertain": False,
                },
                {
                    "platform": "인스타그램",
                    "channel_name": f"{label_prefix} 공식 인스타그램",
                    "url": f"https://instagram.com/{slug}",
                    "evidence": f"공식 홈페이지 SNS 링크 연결 및 프로필 주소 일치({location_text or '가상 목업'})",
                    "confidence": 0.9,
                    "uncertain": False,
                },
                {
                    "platform": "스레드",
                    "channel_name": f"{label_prefix} 공식 스레드",
                    "url": f"https://www.threads.net/@{slug}",
                    "evidence": f"공식 인스타그램 연동 및 홈페이지 SNS 링크 일치({location_text or '가상 목업'})",
                    "confidence": 0.86,
                    "uncertain": False,
                },
            ],
            "restricted_platforms": [],
        }, ensure_ascii=False)

    def classify_content(self, item: ContentItem, products: Sequence[str] = DEFAULT_PRODUCTS) -> RelevanceResult:
        for product in sorted(products, key=len, reverse=True):
            if product and product in item.title:
                return RelevanceResult("relevant", product, f"제목에서 제품명 '{product}' 확인")
            if product and product in item.description:
                return RelevanceResult("relevant", product, f"설명에서 제품명 '{product}' 확인")
            if product and item.matched_product == product:
                return RelevanceResult("relevant", product, f"제품 항목에서 제품명 '{product}' 확인")
        return RelevanceResult("irrelevant", None, "제품명이 확인되지 않아 관련 콘텐츠에서 제외")

    def discover_channels_and_posts(self, hospital: Hospital) -> str:
        location_parts = [part.strip() for part in (hospital.region, hospital.address) if part and part.strip()]
        branch_hash = hashlib.sha256("|".join(location_parts).casefold().encode("utf-8")).hexdigest()[:6] if location_parts else "default"
        homepage = f"https://mock-hospital-{branch_hash}.example.test"
        youtube = "https://youtube.com/@mock-hospital"
        instagram = "https://instagram.com/mock-hospital"
        return json.dumps({
            "channels": [{
                "platform": "인스타그램",
                "channel_name": "목업 공식 계정",
                "url": instagram,
                "evidence": "가상 목업 병원 공식 홈페이지의 SNS 링크",
                "confidence": 0.9,
            }],
            "posts": [{
                "platform": "인스타그램",
                "title": "울트라클리어 목업 병원 소식",
                "url": f"{instagram}/p/mock-hospital-1",
                "published_at": "2026-11-01",
                "summary": "울트라클리어 가상 목업 게시물입니다. 실제 병원 정보와 무관합니다.",
                "channel_url": instagram,
            }],
            "materials": [
                {
                    "platform": "홈페이지",
                    "title": f"{hospital.hospital_name} 진료·예약 안내",
                    "url": f"{homepage}/treatments",
                    "description": "가상 목업 공개 페이지: 주요 치료와 상담·예약 방법을 소개합니다.",
                    "published_at": "2026-10-28",
                    "channel_url": homepage,
                    "summary": "공개 페이지에서 치료 분야와 상담·예약 안내를 확인했습니다.",
                    "topics": ["치료 안내", "상담", "예약"],
                    "treatments": ["목업 레이저 치료"],
                    "care_methods": ["대면 진료"],
                    "consultation_methods": ["전화 상담"],
                    "reservation_methods": ["온라인 예약"],
                    "evidence": [
                        {"category": "treatments", "claim": "목업 레이저 치료", "source_url": f"{homepage}/treatments", "quote": "주요 치료: 목업 레이저 치료"},
                        {"category": "care_methods", "claim": "대면 진료", "source_url": f"{homepage}/treatments", "quote": "대면 진료 안내"},
                        {"category": "consultation_methods", "claim": "전화 상담", "source_url": f"{homepage}/treatments", "quote": "전화 상담 안내"},
                        {"category": "reservation_methods", "claim": "온라인 예약", "source_url": f"{homepage}/treatments", "quote": "온라인 예약 안내"},
                        {"category": "topics", "claim": "치료 안내", "source_url": f"{homepage}/treatments", "quote": "치료 안내 페이지"},
                        {"category": "topics", "claim": "상담", "source_url": f"{homepage}/treatments", "quote": "상담 안내 페이지"},
                        {"category": "topics", "claim": "예약", "source_url": f"{homepage}/treatments", "quote": "예약 안내 페이지"},
                    ],
                },
                {
                    "platform": "유튜브",
                    "title": f"{hospital.hospital_name} 치료실 공개 영상",
                    "url": f"https://youtube.com/watch?v=mock-{branch_hash}",
                    "description": "가상 목업 공개 영상의 제목·설명입니다.",
                    "published_at": "2026-11-02",
                    "channel_url": youtube,
                },
                {
                    "platform": "인스타그램",
                    "title": f"{hospital.hospital_name} 진료실 이야기",
                    "url": f"{instagram}/p/public-material-2",
                    "description": "제품명을 전제로 하지 않는 가상 공개 게시물입니다.",
                    "published_at": "2026-11-03",
                    "channel_url": instagram,
                    "topics": ["병원 운영", "진료실"],
                    "evidence": [
                        {"category": "topics", "claim": "병원 운영", "source_url": f"{instagram}/p/public-material-2", "quote": "병원 운영 소개 게시물"},
                        {"category": "topics", "claim": "진료실", "source_url": f"{instagram}/p/public-material-2", "quote": "진료실 소개 게시물"},
                    ],
                },
            ],
        }, ensure_ascii=False)

    def collect_public_materials(self, hospital: Hospital) -> str:
        return self.discover_channels_and_posts(hospital)

    def analyze_video(self, material: PublicMaterial) -> str:
        return json.dumps({
            "analysis_status": "completed",
            "analysis_scope": "audio_visual",
            "summary": "목업 영상에서 치료실 소개와 상담·예약 안내를 확인했습니다.",
            "treatments": ["목업 레이저 치료"],
            "equipment_introduced": ["목업 레이저 장비"],
            "equipment_usage": [{
                "equipment_name": "목업 레이저 장비",
                "usage_frequency": "사용 장면 2회 확인",
                "evidence": "영상 00:00:18-00:00:31에서 사용 장면 확인",
            }],
            "care_methods": ["대면 진료"],
            "consultation_methods": ["영상 속 전화 상담 안내"],
            "reservation_methods": ["온라인 예약"],
            "topics": ["치료실 소개", "상담", "예약"],
            "evidence": [
                {"category": "treatments", "claim": "목업 레이저 치료", "source_url": material.url, "start_seconds": 18, "end_seconds": 31, "quote": "치료실 소개"},
                {"category": "equipment_introduced", "claim": "목업 레이저 장비", "source_url": material.url, "start_seconds": 34, "end_seconds": 45, "quote": "목업 레이저 장비 소개"},
                {"category": "equipment_usage", "claim": "목업 레이저 장비", "source_url": material.url, "start_seconds": 18, "end_seconds": 31, "quote": "목업 레이저 장비 사용 장면 2회 확인"},
                {"category": "care_methods", "claim": "대면 진료", "source_url": material.url, "start_seconds": 52, "end_seconds": 63, "quote": "대면 진료 안내"},
                {"category": "consultation_methods", "claim": "영상 속 전화 상담 안내", "source_url": material.url, "start_seconds": 52, "end_seconds": 63, "quote": "전화 상담 안내"},
                {"category": "reservation_methods", "claim": "온라인 예약", "source_url": material.url, "start_seconds": 52, "end_seconds": 63, "quote": "온라인 예약 안내"},
                {"category": "topics", "claim": "치료실 소개", "source_url": material.url, "start_seconds": 5, "end_seconds": 15, "quote": "치료실 소개"},
                {"category": "topics", "claim": "상담", "source_url": material.url, "start_seconds": 52, "end_seconds": 63, "quote": "상담 안내"},
                {"category": "topics", "claim": "예약", "source_url": material.url, "start_seconds": 52, "end_seconds": 63, "quote": "예약 안내"},
            ],
        }, ensure_ascii=False)

    def summarize_script(self, script_text: str) -> str:
        sentence = script_text.strip().splitlines()[0][:120] if script_text.strip() else ""
        return f"목업 요약: {sentence}" if sentence else ""

    def summarize_hospital(self, hospital: Hospital) -> str:
        region = hospital.region or "지역 정보 미입력"
        contract = hospital.contract_date.isoformat() if hospital.contract_date else "계약일 미입력"
        return f"{hospital.hospital_name}은 {region}에 있으며 계약일은 {contract}입니다."

    def convert_document_to_markdown(self, source_name: str, extracted_text: str) -> str:
        file_name = source_name.replace("\\", "/").rsplit("/", 1)[-1]
        safe_title = file_name.replace("#", "\\#").replace("[", "\\[").replace("]", "\\]")
        content = extracted_text.strip() or "내용이 없습니다."
        return "\n".join((f"# {safe_title}", "", content))
