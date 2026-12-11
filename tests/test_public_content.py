import json
import os
import re
import subprocess
from datetime import date, datetime, timezone

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtQml, QtWidgets

from hospital_marketing.ai.adapters.local_cli_provider import LocalCLIProvider
from hospital_marketing.ai.mock import MockProvider
from hospital_marketing.domain import AnalysisEvidence, EquipmentUsage, Hospital, PublicMaterial
from hospital_marketing.outputs.dashboard import render_dashboard
from hospital_marketing.outputs.markdown import render_hospital_markdown
from hospital_marketing.public_content import (
    ANALYSIS_COMPLETED,
    ANALYSIS_METADATA_ONLY,
    ANALYSIS_SCOPE_AUDIO_VISUAL,
    ANALYSIS_SCOPE_METADATA,
    COLLECTION_ACCESS_RESTRICTED,
    COLLECTION_AVAILABLE,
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
                "evidence": [
                    {"category": "treatments", "source_url": "https://clinic.example.test/guide", "quote": "레이저 치료 안내"},
                    {"category": "consultation_methods", "source_url": "https://clinic.example.test/guide", "quote": "전화 상담"},
                    {"category": "reservation_methods", "source_url": "https://clinic.example.test/guide", "quote": "온라인 예약"},
                ],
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
    assert materials[0].consultation_methods == ("전화 상담",)
    assert materials[0].reservation_methods == ("온라인 예약",)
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
                {"category": "treatments", "source_url": "https://youtube.com/watch?v=mock-1", "start_seconds": 5, "end_seconds": 15, "quote": "레이저 치료 설명"},
                {"category": "equipment_usage", "source_url": "https://youtube.com/watch?v=mock-1", "start_seconds": 40, "end_seconds": 55, "quote": "사용 장면 2회"},
            ],
        },
        "https://youtube.com/watch?v=mock-1",
    )

    assert analysis.analysis_status == ANALYSIS_COMPLETED
    assert analysis.analysis_scope == ANALYSIS_SCOPE_AUDIO_VISUAL
    assert analysis.treatments == ("레이저 치료",)
    assert analysis.equipment_introduced == ("레이저 장비",)
    assert analysis.equipment_usage == (EquipmentUsage("레이저 장비", "장면 2회", "실제 사용 장면"),)
    assert analysis.evidence[0] == AnalysisEvidence(
        "equipment_introduced", "https://youtube.com/watch?v=mock-1", "장비 소개", 18.0, 31.0
    )


def test_claude_public_materials_prompt_and_response_include_analysis_fields_and_evidence(tmp_path, monkeypatch):
    captured_prompts = []
    claude_response = {
        "channels": [
            {
                "platform": "홈페이지",
                "channel_name": "목업 피부과 공식 홈페이지",
                "url": "https://mock-clinic.example.test",
                "evidence": "주소 일치",
                "confidence": 0.95,
            }
        ],
        "materials": [
            {
                "platform": "홈페이지",
                "title": "진료과목 및 예약 안내",
                "url": "https://mock-clinic.example.test/care",
                "description": "공개 진료 안내",
                "published_at": "2026-11-04",
                "checked_at": "2026-12-11T09:00:00Z",
                "channel_url": "https://mock-clinic.example.test",
                "collection_status": "available",
                "summary": "피부 레이저 치료와 네이버·전화 예약 안내",
                "treatments": ["색소 레이저 치료"],
                "equipment_introduced": ["목업 레이저 A"],
                "care_methods": ["원장 직접 진료"],
                "consultation_methods": ["카카오톡 상담", "전화 상담"],
                "reservation_methods": ["네이버 예약"],
                "topics": ["진료 안내", "예약 방법"],
                "evidence": [
                    {"category": "treatments", "claim": "색소 레이저 치료", "source_url": "https://mock-clinic.example.test/care", "quote": "색소 레이저 치료"},
                    {"category": "equipment_introduced", "claim": "목업 레이저 A", "source_url": "https://mock-clinic.example.test/care", "quote": "보유 장비: 목업 레이저 A"},
                    {"category": "care_methods", "claim": "원장 직접 진료", "source_url": "https://mock-clinic.example.test/care", "quote": "원장 직접 진료"},
                    {"category": "consultation_methods", "claim": "카카오톡 상담", "source_url": "https://mock-clinic.example.test/care", "quote": "카카오톡 상담"},
                    {"category": "consultation_methods", "claim": "전화 상담", "source_url": "https://mock-clinic.example.test/care", "quote": "전화 상담"},
                    {"category": "reservation_methods", "claim": "네이버 예약", "source_url": "https://mock-clinic.example.test/care", "quote": "네이버 예약 가능"},
                    {"category": "topics", "claim": "진료 안내", "source_url": "https://mock-clinic.example.test/care", "quote": "진료 안내 페이지"},
                    {"category": "topics", "claim": "예약 방법", "source_url": "https://mock-clinic.example.test/care", "quote": "예약 방법 안내"},
                ],
            }
        ],
        "posts": [],
        "restricted_platforms": [{"platform": "인스타그램", "reason": "로그인 필요", "url": "https://instagram.com/mock-clinic"}],
    }

    def fake_run(args, **kwargs):
        prompt = kwargs.get("input") or args[2]
        captured_prompts.append(json.loads(prompt))
        return subprocess.CompletedProcess(
            args,
            0,
            json.dumps({"result": json.dumps(claude_response, ensure_ascii=False)}, ensure_ascii=False),
            "",
        )

    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.find_executable", lambda _name: "/bin/claude")
    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.subprocess.run", fake_run)

    raw = LocalCLIProvider("claude", temp_dir=tmp_path).collect_public_materials(
        Hospital("MOCK-001", "목업 피부과", "서울 강남구", address="서울특별시 강남구 테헤란로 101")
    )

    schema_material = captured_prompts[0]["response_schema"]["materials"][0]
    for field in (
        "treatments",
        "equipment_introduced",
        "equipment_usage",
        "care_methods",
        "consultation_methods",
        "reservation_methods",
        "topics",
        "evidence",
        "collection_status",
    ):
        assert field in schema_material
        assert field in captured_prompts[0]["task"]
    assert "claim" in schema_material["evidence"][0]
    assert "claim-level" in captured_prompts[0]["task"]

    materials, restrictions, discarded = parse_public_material_response(raw, "MOCK-001")
    assert discarded == 0
    assert len(materials) == 1
    material = materials[0]
    assert material.treatments == ("색소 레이저 치료",)
    assert material.equipment_introduced == ("목업 레이저 A",)
    assert material.care_methods == ("원장 직접 진료",)
    assert material.consultation_methods == ("카카오톡 상담", "전화 상담")
    assert material.reservation_methods == ("네이버 예약",)
    assert material.topics == ("진료 안내", "예약 방법")
    assert len(material.evidence) == 8
    assert all(item.source_url == "https://mock-clinic.example.test/care" for item in material.evidence)
    assert [(item.platform, item.reason) for item in restrictions] == [("인스타그램", "로그인 필요")]


def test_parser_drops_unverified_claims_without_valid_source_url_or_video_timestamp():
    payload = {
        "materials": [
            {
                "platform": "홈페이지",
                "title": "근거 누락 페이지",
                "url": "https://clinic.example.test/unverified",
                "treatments": ["근거 있는 치료"],
                "equipment_introduced": ["근거 없는 장비"],
                "care_methods": ["잘못된 URL 진료"],
                "reservation_methods": ["근거 없는 예약"],
                "evidence": [
                    {"category": "treatments", "source_url": "https://clinic.example.test/unverified", "quote": "치료 소개"},
                    {"category": "care_methods", "source_url": "javascript:alert(1)", "quote": "잘못된 스킴"},
                    {"category": "reservation_methods", "quote": "source_url 누락"},
                ],
            }
        ]
    }
    materials, _restrictions, discarded = parse_public_material_response(payload, "MOCK-001")
    assert discarded == 0
    material = materials[0]
    assert material.treatments == ("근거 있는 치료",)
    assert material.equipment_introduced == ()
    assert material.care_methods == ()
    assert material.reservation_methods == ()
    assert len(material.evidence) == 1
    assert material.evidence[0].source_url == "https://clinic.example.test/unverified"
    assert material.analysis_error

    audio_visual = parse_video_analysis_response(
        {
            "analysis_status": "completed",
            "analysis_scope": "audio_visual",
            "summary": "영상 분석",
            "treatments": ["타임스탬프 있는 치료"],
            "equipment_introduced": ["타임스탬프 없는 장비"],
            "equipment_usage": [{"equipment_name": "타임스탬프 없는 장비", "usage_frequency": "3회", "evidence": "추정"}],
            "evidence": [
                {"category": "treatments", "source_url": "https://youtube.com/watch?v=mock-2", "start_seconds": 12, "end_seconds": 25, "quote": "치료 설명"},
                {"category": "equipment_introduced", "source_url": "https://youtube.com/watch?v=mock-2", "quote": "시간대 없음"},
            ],
        },
        "https://youtube.com/watch?v=mock-2",
    )
    assert audio_visual.treatments == ("타임스탬프 있는 치료",)
    assert audio_visual.equipment_introduced == ()
    assert audio_visual.equipment_usage == ()
    assert len(audio_visual.evidence) == 1
    assert audio_visual.error_message

    metadata_only = parse_video_analysis_response(
        {
            "analysis_status": "metadata_only",
            "analysis_scope": "metadata",
            "summary": "제목·설명만 확보",
            "treatments": ["설명란 치료"],
            "equipment_introduced": ["근거 없는 장비"],
            "evidence": [
                {"category": "treatments", "source_url": "https://youtube.com/watch?v=mock-3", "quote": "설명란에 기재"},
            ],
        },
        "https://youtube.com/watch?v=mock-3",
    )
    assert metadata_only.analysis_status == ANALYSIS_METADATA_ONLY
    assert metadata_only.analysis_scope == ANALYSIS_SCOPE_METADATA
    assert metadata_only.treatments == ("설명란 치료",)
    assert metadata_only.equipment_introduced == ()


def test_parser_maps_each_claim_to_its_own_evidence_and_rejects_operation_alias():
    source_url = "https://clinic.example.test/guide"
    materials, _restrictions, discarded = parse_public_material_response(
        {
            "materials": [{
                "platform": "홈페이지",
                "title": "혼합 주장",
                "url": source_url,
                "treatments": ["확인 치료", "근거 없는 치료"],
                "equipment_usage": [
                    {"equipment_name": "확인 장비", "usage_frequency": "2회"},
                    {"equipment_name": "근거 없는 장비", "usage_frequency": "매일"},
                ],
                "care_methods": ["확인 진료"],
                "consultation_methods": ["운영 별칭 상담"],
                "reservation_methods": ["운영 별칭 예약"],
                "topics": ["확인 주제", "근거 없는 주제"],
                "evidence": [
                    {"category": "treatments", "claim": "확인 치료", "source_url": source_url, "quote": "확인 치료"},
                    {"category": "treatments", "claim": "근거 없는 치료", "source_url": "javascript:alert(1)", "quote": "추정"},
                    {"category": "equipment_usage", "claim": "확인 장비", "source_url": source_url, "quote": "장비 사용"},
                    {"category": "equipment_usage", "claim": "근거 없는 장비", "source_url": "javascript:alert(1)", "quote": "추정"},
                    {"category": "care_methods", "claim": "확인 진료", "source_url": source_url, "quote": "진료"},
                    {"category": "operation", "claim": "운영 별칭 상담", "source_url": source_url, "quote": "상담"},
                    {"category": "운영", "claim": "운영 별칭 예약", "source_url": source_url, "quote": "예약"},
                    {"category": "topics", "claim": "확인 주제", "source_url": source_url, "quote": "주제"},
                    {"category": "topics", "claim": "근거 없는 주제", "source_url": "javascript:alert(1)", "quote": "추정"},
                ],
            }]
        },
        "MOCK-001",
    )

    assert discarded == 0
    material = materials[0]
    assert material.treatments == ("확인 치료",)
    assert material.equipment_usage == (EquipmentUsage("확인 장비", "2회"),)
    assert material.care_methods == ("확인 진료",)
    assert material.consultation_methods == ()
    assert material.reservation_methods == ()
    assert material.topics == ("확인 주제",)


def test_markdown_and_dashboard_filter_mixed_claims_by_evidence(tmp_path):
    source_url = "https://clinic.example.test/guide"
    material = PublicMaterial(
        hospital_id="MOCK-001",
        platform="홈페이지",
        title="혼합 주장",
        url=source_url,
        treatments=("확인 치료", "미검증 치료"),
        evidence=(
            AnalysisEvidence("treatments", source_url, "확인 치료", claim="확인 치료"),
            AnalysisEvidence("treatments", "javascript:alert(1)", "미검증 치료", claim="미검증 치료"),
        ),
    )
    hospital = Hospital("MOCK-001", "목업 병원")
    markdown = render_hospital_markdown(
        hospital, [], [], [], [], MockProvider(), public_materials=[material]
    )
    assert "확인 치료" in markdown
    assert "미검증 치료" not in markdown

    repository = Repository(tmp_path / "app.db")
    repository.initialize()
    repository.upsert_hospital(hospital)
    repository.save_public_material(material)
    dashboard_path = render_dashboard(repository, tmp_path / "dashboard" / "index.html")
    data_js = (dashboard_path.parent / "data.js").read_text(encoding="utf-8")
    payload = json.loads(data_js.split("=", 1)[1].strip().removesuffix(";"))
    assert payload["hospitals"][0]["public_materials"][0]["treatments"] == ["확인 치료"]
    assert "미검증 치료" not in data_js
    repository.close()


def test_markdown_marks_unverified_claims_as_unconfirmed_instead_of_facts():
    hospital = Hospital("MOCK-001", "목업 병원")
    unverified_page = PublicMaterial(
        hospital_id="MOCK-001",
        platform="홈페이지",
        title="미검증 안내",
        url="https://clinic.example.test/page",
        treatments=("미검증 치료",),
        equipment_introduced=("미검증 장비",),
        equipment_usage=(EquipmentUsage("미검증 장비", "매일", "근거 없음"),),
        care_methods=("미검증 진료",),
        consultation_methods=("미검증 상담",),
        reservation_methods=("미검증 예약",),
        topics=("미검증 주제",),
        evidence=(AnalysisEvidence("treatments", "javascript:alert(1)", "차단될 URL"),),
    )
    unverified_video = PublicMaterial(
        hospital_id="MOCK-001",
        platform="유튜브",
        title="타임스탬프 누락 영상",
        url="https://youtube.com/watch?v=no-ts",
        analysis_status=ANALYSIS_COMPLETED,
        analysis_scope=ANALYSIS_SCOPE_AUDIO_VISUAL,
        treatments=("타임스탬프 없는 치료",),
        evidence=(AnalysisEvidence("treatments", "https://youtube.com/watch?v=no-ts", "시간대 없음", None, None),),
    )

    markdown = render_hospital_markdown(
        hospital,
        [],
        [],
        [],
        [],
        MockProvider(),
        public_materials=[unverified_page, unverified_video],
    )

    for forbidden in ("미검증 치료", "미검증 장비", "미검증 진료", "미검증 상담", "미검증 예약", "미검증 주제", "타임스탬프 없는 치료", "javascript:alert(1)"):
        assert forbidden not in markdown
    assert "- 주요 치료·시술: 미확인 (근거 없음)" in markdown
    assert "- 공개 소개 장비: 미확인 (근거 없음)" in markdown
    assert "- 실제 사용 빈도 관찰: 미확인 (근거 없음)" in markdown
    assert "- 근거:" not in markdown


def test_dashboard_renders_evidence_source_urls_and_collection_status_reasons(tmp_path):
    repository = Repository(tmp_path / "app.db")
    repository.initialize()
    checked_at = datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc)
    repository.upsert_hospital(Hospital("MOCK-001", "목업 병원"))
    repository.save_public_material(
        PublicMaterial(
            hospital_id="MOCK-001",
            platform="유튜브",
            title="치료실 공개",
            url="https://youtube.com/watch?v=mock-1",
            published_at=date(2026, 11, 5),
            checked_at=checked_at,
            collection_status=COLLECTION_AVAILABLE,
            analysis_status=ANALYSIS_COMPLETED,
            analysis_scope=ANALYSIS_SCOPE_AUDIO_VISUAL,
            summary="목업 영상 요약",
            treatments=("검증된 치료",),
            equipment_introduced=("근거 없는 장비",),
            evidence=(
                AnalysisEvidence("treatments", "https://youtube.com/watch?v=mock-1", "치료 설명", 18.0, 31.0),
                AnalysisEvidence("equipment_introduced", "javascript:alert(1)", "차단 URL", 40.0, 50.0),
            ),
        )
    )
    repository.save_public_collection_status(
        "MOCK-001",
        "인스타그램",
        COLLECTION_ACCESS_RESTRICTED,
        "로그인 필요",
        checked_at,
    )
    repository.save_public_collection_status(
        "MOCK-001",
        "유튜브",
        COLLECTION_AVAILABLE,
        "",
        checked_at,
    )

    dashboard_path = render_dashboard(repository, tmp_path / "dashboard" / "index.html")
    html = dashboard_path.read_text(encoding="utf-8")
    data_js = (dashboard_path.parent / "data.js").read_text(encoding="utf-8")
    payload = json.loads(data_js.split("=", 1)[1].strip().removesuffix(";"))
    hospital_data = payload["hospitals"][0]

    material_data = hospital_data["public_materials"][0]
    assert material_data["treatments"] == ["검증된 치료"]
    assert material_data["equipment_introduced"] == []
    assert material_data["collection_status"] == COLLECTION_AVAILABLE
    assert material_data["evidence"] == [
        {
            "category": "treatments",
            "source_url": "https://youtube.com/watch?v=mock-1",
            "quote": "치료 설명",
            "start_seconds": 18.0,
            "end_seconds": 31.0,
        }
    ]
    assert any(
        row["platform"] == "인스타그램" and row["status"] == COLLECTION_ACCESS_RESTRICTED and row["reason"] == "로그인 필요"
        for row in hospital_data["public_collection_status"]
    )
    assert "근거 없는 장비" not in data_js
    assert "javascript:alert(1)" not in data_js + html

    # Renderer must display clickable evidence source URLs and collection status/reasons even for access-restricted platforms.
    assert "h.public_collection_status" in html
    assert "collectionStatusLabel" in html
    assert "timestampUrl(item.source_url,item.start_seconds)" in html
    assert "safeLink(item.source_url,item.source_url)" in html
    assert "s.reason" in html
    assert "m.collection_status" in html
    assert "원본 URL:" in html

    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    renderer_start = scripts[0].index("fmtSec=")
    renderer_end = scripts[0].index("renderContents=")
    renderer_js = scripts[0][renderer_start:renderer_end].rstrip(",")

    _app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    engine = QtQml.QJSEngine()
    harness = (
        "(function(){"
        "function makeNode(tag,cls,text){return{tag:tag,className:cls||'',textContent:text===undefined?'':String(text),"
        "href:'',target:'',rel:'',children:[],append:function(){for(var i=0;i<arguments.length;i++)this.children.push(arguments[i])}}}"
        "var document={createElement:function(tag){return makeNode(tag)},createTextNode:function(txt){return{tag:'#text',textContent:String(txt),children:[]}}};"
        "var el=function(tag,cls,text){return makeNode(tag,cls,text)};"
        "var safeLink=function(label,url){var a=el('a','',label);if(url&&(url.indexOf('https://')===0||url.indexOf('http://')===0)){a.href=url;a.target='_blank';a.rel='noopener noreferrer'}return a};"
        f"const {renderer_js};"
        f"var hospital={json.dumps(hospital_data, ensure_ascii=False)};"
        "var fullDom=renderPublicMaterials(hospital);"
        "var restrictedOnlyDom=renderPublicMaterials({public_materials:[],public_collection_status:hospital.public_collection_status});"
        "return JSON.stringify({fullDom:fullDom,restrictedOnlyDom:restrictedOnlyDom});"
        "})()"
    )
    rendered = engine.evaluate(harness)
    assert not rendered.isError(), rendered.toString()
    assert "t=18s" in rendered.toString()
    dom_result = json.loads(rendered.toString())
    full_dom_json = json.dumps(dom_result["fullDom"], ensure_ascii=False)
    restricted_only_json = json.dumps(dom_result["restrictedOnlyDom"], ensure_ascii=False)
    assert '"href": "https://youtube.com/watch?v=mock-1"' in full_dom_json
    assert "00:18–00:31" in full_dom_json
    assert "로그인 필요" in full_dom_json
    assert "access_restricted" in full_dom_json
    assert "접근 제한" in full_dom_json
    assert "로그인 필요" in restricted_only_json
    assert "access_restricted" in restricted_only_json
    repository.close()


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
