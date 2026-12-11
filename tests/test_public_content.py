from datetime import date, datetime, timezone

from hospital_marketing.ai.mock import MockProvider
from hospital_marketing.domain import AnalysisEvidence, EquipmentUsage, Hospital, PublicMaterial
from hospital_marketing.public_content import (
    ANALYSIS_COMPLETED,
    ANALYSIS_SCOPE_AUDIO_VISUAL,
    COLLECTION_ACCESS_RESTRICTED,
    parse_public_material_response,
    parse_video_analysis_response,
)
from hospital_marketing.repository import Repository
from hospital_marketing.settings import SettingsStore
from hospital_marketing.workflow import ImportWorkflow
from scripts.create_mock_workbooks import build_fixtures


def test_public_material_parser_keeps_non_product_material_and_video_evidence():
    payload = {
        "materials": [
            {
                "platform": "홈페이지",
                "title": "진료·상담·예약 안내",
                "url": "https://clinic.example.test/guide",
                "description": "제품명이 없는 공개 안내 페이지",
                "published_at": "2026-11-04",
                "checked_at": "2026-12-11T09:00:00+09:00",
                "treatments": ["레이저 치료"],
                "consultation_methods": ["전화 상담"],
                "reservation_methods": ["온라인 예약"],
            },
            {
                "platform": "YouTube",
                "title": "치료실 공개",
                "url": "https://youtube.com/watch?v=mock-1",
                "published_at": "2026-11-05T10:00:00+09:00",
                "analysis_status": "metadata_only",
                "analysis_scope": "metadata",
            },
        ],
        "restricted_platforms": [{"platform": "인스타그램", "reason": "로그인 필요"}],
    }

    materials, restrictions, discarded = parse_public_material_response(
        payload,
        "MOCK-001",
        checked_at=datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc),
    )

    assert discarded == 0
    assert len(materials) == 2
    assert materials[0].title == "진료·상담·예약 안내"
    assert materials[0].treatments == ("레이저 치료",)
    assert materials[0].checked_at == datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc)
    assert materials[1].analysis_status == "metadata_only"
    assert materials[1].analysis_scope == "metadata"
    assert [(item.platform, item.reason) for item in restrictions] == [("인스타그램", "로그인 필요")]


def test_video_analysis_parser_preserves_timestamped_source_and_usage_frequency():
    analysis = parse_video_analysis_response(
        {
            "analysis_status": "completed",
            "analysis_scope": "audio_visual",
            "summary": "치료실과 장비 소개를 확인했습니다.",
            "treatments": ["레이저 치료"],
            "equipment_introduced": ["레이저 장비"],
            "equipment_usage": [{"equipment_name": "레이저 장비", "usage_frequency": "장면 2회", "evidence": "실제 사용 장면"}],
            "evidence": [
                {"category": "equipment_introduced", "source_url": "https://youtube.com/watch?v=mock-1", "start_seconds": 18, "end_seconds": 31, "quote": "장비 소개"},
            ],
        },
        "https://youtube.com/watch?v=mock-1",
    )

    assert analysis.analysis_status == ANALYSIS_COMPLETED
    assert analysis.analysis_scope == ANALYSIS_SCOPE_AUDIO_VISUAL
    assert analysis.equipment_usage == (EquipmentUsage("레이저 장비", "장면 2회", "실제 사용 장면"),)
    assert analysis.evidence[0] == AnalysisEvidence(
        "equipment_introduced", "https://youtube.com/watch?v=mock-1", "장비 소개", 18.0, 31.0
    )


def test_repository_round_trip_preserves_public_material_analysis_and_checked_date(tmp_path):
    repository = Repository(tmp_path / "app.db")
    repository.initialize()
    repository.upsert_hospital(Hospital("MOCK-001", "목업 병원"))
    material = PublicMaterial(
        hospital_id="MOCK-001",
        platform="유튜브",
        title="치료실 공개",
        url="https://youtube.com/watch?v=mock-1",
        published_at=date(2026, 11, 5),
        checked_at=datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc),
        analysis_status=ANALYSIS_COMPLETED,
        analysis_scope=ANALYSIS_SCOPE_AUDIO_VISUAL,
        summary="목업 요약",
        treatments=("레이저 치료",),
        equipment_introduced=("레이저 장비",),
        equipment_usage=(EquipmentUsage("레이저 장비", "장면 2회", "타임스탬프 근거"),),
        evidence=(AnalysisEvidence("treatment", "https://youtube.com/watch?v=mock-1", "치료", 10, 20),),
    )
    repository.save_public_material(material)

    assert repository.list_public_materials("MOCK-001") == [material]
    repository.save_public_collection_status("MOCK-001", "인스타그램", COLLECTION_ACCESS_RESTRICTED, "로그인 필요", material.checked_at)
    assert repository.list_public_collection_status("MOCK-001")[0]["reason"] == "로그인 필요"
    repository.close()


def test_mock_workflow_collects_all_public_materials_and_analyzes_youtube_without_product_filter(tmp_path):
    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    target = tmp_path / "target"

    result = ImportWorkflow(settings_store=SettingsStore(tmp_path / "settings.json")).run(
        fixtures / "initial", target, mock_mode=True
    )

    assert result.public_materials_collected == 9
    assert result.video_analyses_completed == 3
    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    materials = repository.list_public_materials("MOCK-001")
    assert len(materials) == 3
    assert {item.platform for item in materials} == {"홈페이지", "유튜브", "인스타그램"}
    video = next(item for item in materials if item.platform == "유튜브")
    assert video.analysis_scope == ANALYSIS_SCOPE_AUDIO_VISUAL
    assert video.evidence[0].source_url == video.url
    assert video.equipment_introduced == ("목업 레이저 장비",)
    repository.close()

    data_js = (target / "dashboard" / "data.js").read_text(encoding="utf-8")
    wiki = (target / "wiki" / "MOCK-001.md").read_text(encoding="utf-8")
    assert "진료·예약 안내" in data_js
    assert "공개 채널 자료 분석" in wiki
    assert "00:18–00:31" in wiki
    assert "제품명" not in "진료·예약 안내"  # public material is not product-filtered


def test_video_analysis_failure_keeps_metadata_and_marks_partial_result(tmp_path):
    class FailingVideoProvider(MockProvider):
        def analyze_video(self, _material):
            from hospital_marketing.providers import ProviderRequestError

            raise ProviderRequestError("영상 접근 제한")

    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    target = tmp_path / "target"
    from hospital_marketing.ai.registry import ProviderRegistry

    result = ImportWorkflow(
        settings_store=SettingsStore(tmp_path / "settings.json"),
        provider_registry=ProviderRegistry({"mock": lambda **_: FailingVideoProvider()}),
    ).run(fixtures / "initial", target, mock_mode=True)

    assert result.video_analysis_failures == 3
    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    video = next(item for item in repository.list_public_materials("MOCK-001") if item.platform == "유튜브")
    assert video.title.endswith("치료실 공개 영상")
    assert video.analysis_status == "failed"
    assert video.analysis_scope == "metadata"
    assert video.analysis_error == "영상 접근 제한"
    repository.close()
