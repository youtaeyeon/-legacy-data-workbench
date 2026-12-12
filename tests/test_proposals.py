from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timezone
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from docx import Document
from PySide6 import QtCore, QtWidgets

from hospital_marketing.domain import (
    AnalysisEvidence,
    Channel,
    ContentItem,
    EquipmentUsage,
    Hospital,
    HospitalReview,
    PublicMaterial,
)
from hospital_marketing.outputs.dashboard import render_dashboard
from hospital_marketing.proposals import (
    build_hospital_proposal_draft,
    save_proposal_files,
)
from hospital_marketing.repository import Repository
from hospital_marketing.settings import AppSettings, SettingsStore
from hospital_marketing.ui.main_window import MainWindow
from hospital_marketing.ui.proposal_draft_dialog import ProposalDraftDialog
from hospital_marketing.workflow import ImportWorkflow


def _seed_reviewed_hospital(tmp_path: Path) -> tuple[Repository, Path]:
    target_dir = tmp_path / "target"
    repository = Repository(target_dir / "data" / "app.db")
    repository.initialize()
    repository.upsert_hospital(
        Hospital(
            "HOSP-109",
            "목업 피부과의원",
            "서울 강남구",
            date(2026, 2, 1),
            datetime(2026, 2, 1, 9, 0),
            "서울특별시 강남구 테헤란로 109",
        )
    )
    repository.save_hospital_summary("HOSP-109", "기본 자동 생성 요약")
    repository.add_channel(Channel("HOSP-109", "홈페이지", "목업 피부과 공식 홈페이지", "https://clinic-ok.example.test"))
    repository.add_channel(Channel("HOSP-109", "유튜브", "목업 피부과 공식 유튜브", "https://youtube.com/@clinic-ok"))
    repository.add_channel(Channel("HOSP-109", "인스타그램", "잘못 연결된 타병원 인스타", "https://instagram.com/wrong-clinic"))
    repository.add_channel(Channel("HOSP-109", "인스타그램", "목업 피부과 공식 인스타", "https://instagram.com/wrong-clinic-2"))

    # Verified homepage material (active)
    repository.save_public_material(
        PublicMaterial(
            hospital_id="HOSP-109",
            platform="홈페이지",
            title="진료 및 예약 안내",
            url="https://clinic-ok.example.test/treatments",
            description="주요 치료와 예약 안내 페이지",
            published_at=date(2026, 10, 10),
            checked_at=datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc),
            channel_url="https://clinic-ok.example.test",
            summary="공식 홈페이지에서 레이저 치료와 온라인 예약 절차를 안내합니다.",
            treatments=("목업 레이저 치료",),
            consultation_methods=("전화 상담",),
            reservation_methods=("온라인 예약",),
            evidence=(
                AnalysisEvidence(
                    "treatments",
                    "https://clinic-ok.example.test/treatments",
                    "주요 치료: 목업 레이저 치료",
                    claim="목업 레이저 치료",
                ),
                AnalysisEvidence(
                    "consultation_methods",
                    "https://clinic-ok.example.test/treatments",
                    "전화 상담 가능",
                    claim="전화 상담",
                ),
                AnalysisEvidence(
                    "reservation_methods",
                    "https://clinic-ok.example.test/treatments",
                    "온라인 예약 안내",
                    claim="온라인 예약",
                ),
            ),
        )
    )
    # Verified YouTube video material (active) with timestamps
    repository.save_public_material(
        PublicMaterial(
            hospital_id="HOSP-109",
            platform="유튜브",
            title="진료실 장비 소개 영상",
            url="https://youtube.com/watch?v=clinic-ok-vid1",
            description="장비 소개 영상",
            published_at=date(2026, 10, 20),
            checked_at=datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc),
            channel_url="https://youtube.com/@clinic-ok",
            analysis_status="completed",
            analysis_scope="audio_visual",
            summary="진료실에서 사용하는 장비를 원장님이 직접 설명합니다.",
            equipment_introduced=("목업 레이저 장비",),
            equipment_usage=(EquipmentUsage("목업 레이저 장비", "사용 장면 2회 확인", "00:18-00:31 시연"),),
            evidence=(
                AnalysisEvidence(
                    "equipment_introduced",
                    "https://youtube.com/watch?v=clinic-ok-vid1",
                    "장비 소개 구간",
                    start_seconds=18,
                    end_seconds=31,
                    claim="목업 레이저 장비",
                ),
                AnalysisEvidence(
                    "equipment_usage",
                    "https://youtube.com/watch?v=clinic-ok-vid1",
                    "시연 2회 확인",
                    start_seconds=18,
                    end_seconds=31,
                    claim="목업 레이저 장비",
                ),
            ),
        )
    )
    # Material belonging to the WRONG Instagram channel (must be excluded when channel is excluded!)
    repository.save_public_material(
        PublicMaterial(
            hospital_id="HOSP-109",
            platform="인스타그램",
            title="타병원 잘못 연결된 게시물",
            url="https://instagram.com/wrong-clinic/p/bad-post",
            description="잘못 연결된 계정의 게시물",
            published_at=date(2026, 10, 25),
            checked_at=datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc),
            channel_url="https://instagram.com/wrong-clinic",
            summary="타병원 홍보 문구입니다.",
            treatments=("타병원 전용 시술",),
            evidence=(
                AnalysisEvidence(
                    "treatments",
                    "https://instagram.com/wrong-clinic/p/bad-post",
                    "타병원 전용 시술 안내",
                    claim="타병원 전용 시술",
                ),
            ),
        )
    )
    # Material belonging to similar-prefix valid Instagram channel (must stay!)
    repository.save_public_material(
        PublicMaterial(
            hospital_id="HOSP-109",
            platform="인스타그램",
            title="공식 인스타 진료 안내",
            url="https://instagram.com/wrong-clinic-2/p/valid-post",
            description="실제 공식 인스타 게시물",
            published_at=date(2026, 10, 26),
            checked_at=datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc),
            channel_url="https://instagram.com/wrong-clinic-2",
            summary="공식 인스타 채널 안내입니다.",
            topics=("피부 관리 Q&A",),
            evidence=(
                AnalysisEvidence(
                    "topics",
                    "https://instagram.com/wrong-clinic-2/p/valid-post",
                    "피부 관리 Q&A",
                    claim="피부 관리 Q&A",
                ),
            ),
        )
    )
    # Legacy ContentItem on the wrong channel (must also be excluded)
    repository.add_content(
        ContentItem(
            "HOSP-109",
            "인스타그램",
            "타병원 잘못된 피드",
            "https://instagram.com/wrong-clinic/p/legacy-bad",
            "잘못 연결된 피드",
            date(2026, 10, 27),
            None,
            "pending",
            None,
        )
    )
    return repository, target_dir


def test_repository_persists_hospital_review_and_dashboard_reads_it(tmp_path):
    repository, target_dir = _seed_reviewed_hospital(tmp_path)

    initial = repository.get_hospital_review("HOSP-109")
    assert initial.summary == "기본 자동 생성 요약"
    assert initial.planning_memo == ""
    assert initial.review_status == "not_started"
    assert initial.excluded_channels == ()

    repository.save_hospital_review(
        HospitalReview(
            hospital_id="HOSP-109",
            summary="검토 완료된 병원 요약",
            planning_memo="원장님 Q&A 숏폼 강화\n예약 링크 통일",
            review_status="approved",
            excluded_channels=("https://instagram.com/wrong-clinic",),
        )
    )
    repository.close()

    reopened = Repository(target_dir / "data" / "app.db")
    reopened.initialize()
    saved = reopened.get_hospital_review("HOSP-109")
    assert saved.summary == "검토 완료된 병원 요약"
    assert saved.planning_memo == "원장님 Q&A 숏폼 강화\n예약 링크 통일"
    assert saved.review_status == "approved"
    assert saved.excluded_channels == ("https://instagram.com/wrong-clinic",)

    dashboard = render_dashboard(reopened, target_dir / "dashboard" / "index.html")
    data_js = (dashboard.parent / "data.js").read_text(encoding="utf-8")
    payload = json.loads(data_js.split("=", 1)[1].strip().removesuffix(";"))
    record = payload["hospitals"][0]
    assert record["summary"] == "검토 완료된 병원 요약"
    assert record["planning_memo"] == "원장님 Q&A 숏폼 강화\n예약 링크 통일"
    assert record["review_status"] == "approved"
    assert record["excluded_channels"] == ["https://instagram.com/wrong-clinic"]
    # Original channels remain preserved in DB.
    assert len(reopened.list_channels("HOSP-109")) == 4
    reopened.close()


def test_proposal_draft_separates_facts_and_proposals_includes_links_and_drops_excluded_channels(tmp_path):
    repository, _ = _seed_reviewed_hospital(tmp_path)
    review = repository.save_hospital_review(
        HospitalReview(
            hospital_id="HOSP-109",
            summary="강남권 피부과로 레이저 치료와 원장님 설명 영상이 강점입니다.",
            planning_memo="초진 예약 전환 개선\n원장님 Q&A 릴스 주 2회 제안",
            review_status="approved",
            excluded_channels=("https://instagram.com/wrong-clinic",),
        )
    )

    draft = build_hospital_proposal_draft(repository, "HOSP-109", review=review, generated_on=date(2026, 12, 11))
    md = draft.markdown

    # All 5 required sections + sources
    for heading in (
        "## 1. 병원 현황",
        "## 2. 마케팅 기회",
        "## 3. 채널별 운영 방향",
        "## 4. 콘텐츠 아이디어",
        "## 5. 첫 달 실행 계획",
        "## 6. 참고 출처 (공개 자료 근거 목록)",
    ):
        assert heading in md

    # Clear separation of verified facts vs agency proposals vs internal review
    assert "### [공개 자료 확인 사실]" in md
    assert "### [내부 검토 요약 및 메모]" in md
    assert "### [대행사 제안]" in md
    assert "- [사실]" in md
    assert "[대행사 제안]" in md

    # Reviewed summary & planning memo reflected
    assert "강남권 피부과로 레이저 치료와 원장님 설명 영상이 강점입니다." in md
    assert "초진 예약 전환 개선" in md
    assert "원장님 Q&A 릴스 주 2회 제안" in md
    assert "검토 완료" in md

    # Facts include source links including YouTube timestamp link
    assert "https://clinic-ok.example.test/treatments" in md
    assert "https://youtube.com/watch?v=clinic-ok-vid1&t=18s" in md
    assert "00:18–00:31" in md
    assert "목업 레이저 치료" in md
    assert "목업 레이저 장비" in md

    # Similar-prefix valid Instagram channel MUST remain
    assert "https://instagram.com/wrong-clinic-2" in md
    assert "피부 관리 Q&A" in md

    # Excluded channel and ALL its materials/contents/claims MUST be absent from draft & sources
    assert "https://instagram.com/wrong-clinic)" not in md
    assert "https://instagram.com/wrong-clinic/" not in md
    assert "잘못 연결된 타병원 인스타" not in md
    assert "타병원 전용 시술" not in md
    assert "타병원 잘못 연결된 게시물" not in md
    assert "타병원 잘못된 피드" not in md
    assert all("wrong-clinic/p/" not in src.url and src.url != "https://instagram.com/wrong-clinic" for src in draft.sources)
    assert all(ch.url != "https://instagram.com/wrong-clinic" for ch in draft.active_channels)

    # First month plan has Weeks 1-4
    for week in ("1주차", "2주차", "3주차", "4주차"):
        assert week in md
    repository.close()


def test_proposal_draft_excludes_youtube_video_by_channel_url_and_platform_fallback(tmp_path):
    repository, _ = _seed_reviewed_hospital(tmp_path)
    # Add a YouTube material without channel_url to verify platform-level fallback when the only YouTube channel is excluded
    repository.save_public_material(
        PublicMaterial(
            hospital_id="HOSP-109",
            platform="유튜브",
            title="채널 URL 없는 유튜브 영상",
            url="https://youtube.com/watch?v=no-channel-url",
            channel_url=None,
            summary="유튜브 채널 제외 시 함께 빠져야 합니다.",
            treatments=("제외 대상 유튜브 시술",),
            evidence=(
                AnalysisEvidence(
                    "treatments",
                    "https://youtube.com/watch?v=no-channel-url",
                    "제외 대상 시술",
                    claim="제외 대상 유튜브 시술",
                ),
            ),
        )
    )
    review = HospitalReview(
        hospital_id="HOSP-109",
        summary="유튜브 오연결 제외 테스트",
        planning_memo="홈페이지 중심 개편",
        review_status="in_review",
        excluded_channels=("https://youtube.com/@clinic-ok",),
    )

    draft = build_hospital_proposal_draft(repository, "HOSP-109", review=review)

    assert "youtube.com/@clinic-ok" not in draft.markdown
    assert "clinic-ok-vid1" not in draft.markdown
    assert "no-channel-url" not in draft.markdown
    assert "제외 대상 유튜브 시술" not in draft.markdown
    assert "목업 레이저 장비" not in draft.markdown
    # Active homepage still remains with link
    assert "https://clinic-ok.example.test/treatments" in draft.markdown
    repository.close()


def test_proposal_draft_ai_provider_enrichment_filters_excluded_references_and_falls_back(tmp_path):
    repository, _ = _seed_reviewed_hospital(tmp_path)
    review = HospitalReview(
        hospital_id="HOSP-109",
        summary="검토 요약",
        planning_memo="가을 캠페인 집중",
        review_status="approved",
        excluded_channels=("https://instagram.com/wrong-clinic",),
    )

    class EnrichingProvider:
        def draft_marketing_proposal(self, context):
            assert context["hospital_name"] == "목업 피부과의원"
            return json.dumps({
                "marketing_opportunities": [
                    "강남 직장인 야간 상담 수요 공략",
                    "잘못 연결된 https://instagram.com/wrong-clinic 채널 홍보",
                ],
                "content_ideas": [
                    {
                        "title": "퇴근 후 피부관리 5분 가이드",
                        "platform": "유튜브",
                        "format_type": "숏폼",
                        "target_audience": "강남권 직장인",
                        "proposal_summary": "온라인 예약 동선을 강조한 숏폼 시리즈",
                        "reference_urls": [
                            "https://clinic-ok.example.test/treatments",
                            "https://instagram.com/wrong-clinic/p/bad-post",
                        ],
                    }
                ],
                "first_month_plan": [
                    {
                        "week": "1주차",
                        "focus": "캠페인 세팅",
                        "tasks": ["예약 링크 점검"],
                        "deliverable": "세팅 체크리스트",
                    }
                ],
            }, ensure_ascii=False)

    draft = build_hospital_proposal_draft(repository, "HOSP-109", review=review, provider=EnrichingProvider())
    assert "강남 직장인 야간 상담 수요 공략" in draft.markdown
    assert "퇴근 후 피부관리 5분 가이드" in draft.markdown
    assert "잘못 연결된 https://instagram.com/wrong-clinic" not in draft.markdown
    assert "https://instagram.com/wrong-clinic)" not in draft.markdown
    assert "https://instagram.com/wrong-clinic/" not in draft.markdown
    assert "https://instagram.com/wrong-clinic-2" in draft.markdown

    class FailingProvider:
        def draft_marketing_proposal(self, _context):
            raise RuntimeError("temporary error")

    fallback = build_hospital_proposal_draft(repository, "HOSP-109", review=review, provider=FailingProvider())
    assert "## 1. 병원 현황" in fallback.markdown
    assert "## 5. 첫 달 실행 계획" in fallback.markdown
    repository.close()


def test_save_proposal_files_exports_editable_markdown_and_docx_preserving_user_edits(tmp_path):
    repository, target_dir = _seed_reviewed_hospital(tmp_path)
    review = HospitalReview(
        hospital_id="HOSP-109",
        summary="검토 요약",
        planning_memo="핵심 메모",
        review_status="approved",
        excluded_channels=("https://instagram.com/wrong-clinic",),
    )
    draft = build_hospital_proposal_draft(repository, "HOSP-109", review=review)
    edited_markdown = draft.markdown + "\n## 담당자 추가 메모\n\n- 고객사 미팅 전 예산안 별도 첨부\n"

    saved = save_proposal_files(target_dir, "HOSP-109", edited_markdown, export_docx=True)

    assert saved.markdown_path == target_dir / "proposals" / "HOSP-109_proposal.md"
    assert saved.docx_path == target_dir / "proposals" / "HOSP-109_proposal.docx"
    assert saved.markdown_path.is_file()
    assert saved.docx_path.is_file()
    assert "고객사 미팅 전 예산안 별도 첨부" in saved.markdown_path.read_text(encoding="utf-8")

    document = Document(str(saved.docx_path))
    full_text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    table_text = "\n".join(
        cell.text for table in document.tables for row in table.rows for cell in row.cells
    )
    combined = full_text + "\n" + table_text
    assert "목업 피부과의원 마케팅 제안서 초안" in combined
    assert "[공개 자료 확인 사실]" in combined
    assert "[대행사 제안]" in combined
    assert "고객사 미팅 전 예산안 별도 첨부" in combined
    assert "https://clinic-ok.example.test/treatments" in combined
    assert "1주차" in table_text and "4주차" in table_text
    assert "wrong-clinic/p/" not in combined
    repository.close()


def _wait_for_condition(app, condition, *, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("dashboard browser condition timed out")


def _run_js(app, page, script, *, timeout=10):
    values = []
    page.runJavaScript(script, values.append)
    _wait_for_condition(app, lambda: bool(values), timeout=timeout)
    return values[0]


def _load_dashboard(app, page, dashboard: Path):
    html = dashboard.read_text(encoding="utf-8")
    data_js = (dashboard.parent / "data.js").read_text(encoding="utf-8")
    html = html.replace('<script src="data.js"></script>', f"<script>{data_js}</script>")
    loaded = []
    page.loadFinished.connect(loaded.append)
    page.setHtml(html, QtCore.QUrl("http://127.0.0.1/"))
    _wait_for_condition(app, lambda: bool(loaded))
    page.loadFinished.disconnect(loaded.append)
    assert loaded[-1] is True


def test_dashboard_proposal_draft_generation_editing_exclusion_and_persistence_in_browser(tmp_path, monkeypatch):
    monkeypatch.setenv("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")
    from PySide6.QtWebEngineCore import QWebEnginePage

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    page = QWebEnginePage()
    repository, target_dir = _seed_reviewed_hospital(tmp_path)
    dashboard = target_dir / "dashboard" / "index.html"

    try:
        render_dashboard(repository, dashboard)
        _load_dashboard(app, page, dashboard)
        _run_js(app, page, "localStorage.clear(); document.startViewTransition = undefined; true")
        _run_js(app, page, "document.querySelector('[data-view=\"hospitals\"]').click(); true")
        _wait_for_condition(
            app,
            lambda: _run_js(app, page, "document.querySelectorAll('#hospitals .hospital-row:not(.hospital-head)').length") == 1,
        )
        _run_js(app, page, "document.querySelector('#hospitals .hospital-row:not(.hospital-head)').click(); true")
        _wait_for_condition(app, lambda: _run_js(app, page, "Boolean(document.getElementById('generate-proposal-button'))"))

        # Edit review summary, memo, status, and exclude the wrong Instagram channel
        generated = json.loads(
            _run_js(
                app,
                page,
                """
                (() => {
                    const summary = document.getElementById('review-summary-input');
                    summary.value = '브라우저 검토 완료 요약입니다.';
                    summary.dispatchEvent(new Event('input', {bubbles: true}));
                    const memo = document.getElementById('planning-memo-input');
                    memo.value = '신규 환자 상담 전환 강화';
                    memo.dispatchEvent(new Event('input', {bubbles: true}));
                    const status = document.getElementById('review-status-input');
                    status.value = 'approved';
                    status.dispatchEvent(new Event('change', {bubbles: true}));
                    // Exclude the wrong Instagram channel row
                    const rows = [...document.querySelectorAll('.review-channel-row')];
                    const wrongRow = rows.find(r => r.textContent.includes('잘못 연결된 타병원 인스타'));
                    wrongRow.querySelector('.btn').click();
                    // Re-set inputs after channel toggle re-render and generate proposal
                    document.getElementById('review-summary-input').value = '브라우저 검토 완료 요약입니다.';
                    document.getElementById('planning-memo-input').value = '신규 환자 상담 전환 강화';
                    document.getElementById('review-status-input').value = 'approved';
                    document.getElementById('generate-proposal-button').click();
                    const editor = document.getElementById('proposal-draft-editor');
                    const previewLinks = [...document.querySelectorAll('#proposal-preview a')].map(a => a.href);
                    return JSON.stringify({
                        text: editor ? editor.value : '',
                        previewLinks,
                    });
                })()
                """,
            )
        )
        draft_text = generated["text"]
        assert "## 1. 병원 현황" in draft_text
        assert "## 2. 마케팅 기회" in draft_text
        assert "## 3. 채널별 운영 방향" in draft_text
        assert "## 4. 콘텐츠 아이디어" in draft_text
        assert "## 5. 첫 달 실행 계획" in draft_text
        assert "## 6. 참고 출처 (공개 자료 근거 목록)" in draft_text
        assert "### [공개 자료 확인 사실]" in draft_text
        assert "### [대행사 제안]" in draft_text
        assert "브라우저 검토 완료 요약입니다." in draft_text
        assert "신규 환자 상담 전환 강화" in draft_text
        assert "https://clinic-ok.example.test/treatments" in draft_text
        assert "https://youtube.com/watch?v=clinic-ok-vid1&t=18s" in draft_text
        # Excluded channel MUST NOT appear in draft text or clickable preview links
        assert "잘못 연결된 타병원 인스타" not in draft_text
        assert "타병원 전용 시술" not in draft_text
        assert "https://instagram.com/wrong-clinic/p/bad-post" not in draft_text
        assert "https://instagram.com/wrong-clinic)" not in draft_text
        assert all("wrong-clinic/p/" not in href and href.rstrip("/") != "https://instagram.com/wrong-clinic" for href in generated["previewLinks"])
        assert any("clinic-ok.example.test/treatments" in href for href in generated["previewLinks"])

        # Edit proposal draft manually (including XSS test string) and save
        after_edit = json.loads(
            _run_js(
                app,
                page,
                """
                (() => {
                    const editor = document.getElementById('proposal-draft-editor');
                    editor.value += '\\n- 담당자 수동 편집 항목 <img src=x onerror=alert(1)>';
                    editor.dispatchEvent(new Event('input', {bubbles: true}));
                    document.getElementById('proposal-save-button').click();
                    return JSON.stringify({
                        imgCount: document.querySelectorAll('#proposal-preview img').length,
                        previewText: document.getElementById('proposal-preview').textContent,
                    });
                })()
                """,
            )
        )
        assert after_edit["imgCount"] == 0
        assert "담당자 수동 편집 항목" in after_edit["previewText"]

        # Regenerate dashboard files and reload -> saved edited draft persists!
        render_dashboard(repository, dashboard)
        _load_dashboard(app, page, dashboard)
        _run_js(app, page, "document.startViewTransition = undefined; true")
        _run_js(app, page, "document.querySelector('[data-view=\"hospitals\"]').click(); true")
        _wait_for_condition(
            app,
            lambda: _run_js(app, page, "document.querySelectorAll('#hospitals .hospital-row:not(.hospital-head)').length") == 1,
        )
        _run_js(app, page, "document.querySelector('#hospitals .hospital-row:not(.hospital-head)').click(); true")
        _wait_for_condition(app, lambda: _run_js(app, page, "Boolean(document.querySelector('[data-tab=\"proposal\"]'))"))
        _run_js(app, page, "document.querySelector('[data-tab=\"proposal\"]').click(); true")
        restored_text = _run_js(app, page, "document.getElementById('proposal-draft-editor').value")
        assert "담당자 수동 편집 항목" in restored_text
    finally:
        page.deleteLater()
        app.processEvents()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
        del page
        repository.close()


def test_proposal_draft_dialog_and_main_window_end_to_end(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    repository, target_dir = _seed_reviewed_hospital(tmp_path)
    repository.close()

    opened_paths: list[Path] = []
    settings_store = SettingsStore(tmp_path / "settings.json")
    settings_store.save(AppSettings(target_dir=target_dir, mock_mode=True, provider_id="mock"))
    window = MainWindow(settings_store, ImportWorkflow(settings_store), open_path=opened_paths.append)
    assert window.proposal_draft_button.isEnabled()

    dialog = ProposalDraftDialog(target_dir, open_path=opened_paths.append, parent=window)
    dialog.summary_edit.setPlainText("데스크톱 검토 요약")
    dialog.memo_edit.setPlainText("첫 달 릴스 집중 운영")
    approved_index = dialog.review_status_combo.findData("approved")
    dialog.review_status_combo.setCurrentIndex(approved_index)

    # Uncheck the wrong Instagram channel
    unchecked = False
    for row in range(dialog.channel_list.count()):
        item = dialog.channel_list.item(row)
        if item.data(QtCore.Qt.ItemDataRole.UserRole) == "https://instagram.com/wrong-clinic":
            item.setCheckState(QtCore.Qt.CheckState.Unchecked)
            unchecked = True
    assert unchecked

    dialog.generate_button.click()
    draft_text = dialog.draft_editor.toPlainText()
    assert "데스크톱 검토 요약" in draft_text
    assert "첫 달 릴스 집중 운영" in draft_text
    assert "https://clinic-ok.example.test/treatments" in draft_text
    assert "wrong-clinic/p/" not in draft_text
    assert "잘못 연결된 타병원 인스타" not in draft_text

    # Edit draft directly in dialog and save (.md + .docx)
    dialog.draft_editor.setPlainText(draft_text + "\n- 담당자 최종 검토 코멘트\n")
    dialog.save_files_button.click()

    assert dialog.saved_files is not None
    assert dialog.saved_files.markdown_path.is_file()
    assert dialog.saved_files.docx_path is not None and dialog.saved_files.docx_path.is_file()
    assert "담당자 최종 검토 코멘트" in dialog.saved_files.markdown_path.read_text(encoding="utf-8")

    dialog.open_docx_button.click()
    dialog.open_md_button.click()
    assert opened_paths == [dialog.saved_files.docx_path, dialog.saved_files.markdown_path]

    # Verify DB persisted review and dashboard was refreshed
    check_repo = Repository(target_dir / "data" / "app.db")
    check_repo.initialize()
    saved_review = check_repo.get_hospital_review("HOSP-109")
    assert saved_review.summary == "데스크톱 검토 요약"
    assert saved_review.planning_memo == "첫 달 릴스 집중 운영"
    assert saved_review.review_status == "approved"
    assert saved_review.excluded_channels == ("https://instagram.com/wrong-clinic",)
    check_repo.close()
    dialog.close()
    window.close()
    app.processEvents()


def test_acceptance_existing_hospital_and_excel_import_to_proposal_without_products(tmp_path):
    """Issue #109 acceptance: imported hospitals can produce proposals without product names."""

    # Flow A: An existing imported hospital can be reviewed and turned into a proposal.
    existing_target = tmp_path / "existing-target"
    existing_repo = Repository(existing_target / "data" / "app.db")
    existing_repo.initialize()
    existing_hospital = Hospital(
        "EXCEL-109",
        "기존 목업의원",
        "부산 해운대구",
        address="부산광역시 해운대구 센텀로 10",
    )
    existing_repo.upsert_hospital(existing_hospital)
    existing_repo.add_channel(Channel(
        existing_hospital.hospital_id,
        "홈페이지",
        "기존 목업의원 공식 홈페이지",
        "https://existing-clinic.example.test",
    ))
    existing_repo.add_channel(Channel(
        existing_hospital.hospital_id,
        "유튜브",
        "기존 목업의원 공식 유튜브",
        "https://youtube.com/@existing-clinic",
    ))
    existing_repo.add_channel(Channel(
        existing_hospital.hospital_id,
        "스레드",
        "기존 목업의원 공식 스레드",
        "https://threads.net/@existing-clinic",
    ))
    threads_url = "https://threads.net/@existing-clinic"
    review = existing_repo.save_hospital_review(
        HospitalReview(
            hospital_id=existing_hospital.hospital_id,
            summary="해운대 지역 기존 조사 병원입니다.",
            planning_memo="유튜브·인스타그램 중심 브랜딩 제안",
            review_status="approved",
            excluded_channels=(threads_url,),
        )
    )
    existing_draft = build_hospital_proposal_draft(
        existing_repo,
        existing_hospital.hospital_id,
        review=review,
    )
    existing_saved = save_proposal_files(
        existing_target,
        existing_hospital.hospital_id,
        existing_draft.markdown,
    )
    assert existing_saved.markdown_path.is_file()
    assert existing_saved.docx_path is not None and existing_saved.docx_path.is_file()
    assert "해운대 지역 기존 조사 병원입니다." in existing_draft.markdown
    assert "유튜브·인스타그램 중심 브랜딩 제안" in existing_draft.markdown
    assert threads_url not in existing_draft.markdown
    assert "### [공개 자료 확인 사실]" in existing_draft.markdown
    assert "### [대행사 제안]" in existing_draft.markdown
    existing_repo.close()

    # Flow B: Excel import -> source-backed public analysis -> review -> editable proposal draft (no product keywords)
    excel_source = tmp_path / "excel-source"
    excel_source.mkdir()
    excel_source.joinpath("hospitals.csv").write_text(
        "hospital_id,hospital_name,region,contract_date\nCSV-109,엑셀등록 목업병원,대전 서구,2026-11-01\n",
        encoding="utf-8",
    )
    excel_target = tmp_path / "excel-target"
    settings_store = SettingsStore(tmp_path / "excel-settings.json")
    settings_store.save(
        AppSettings(
            provider_id="mock",
            mock_mode=True,
            auto_collect_hospital_channels=True,
            product_keywords=(),
        )
    )
    workflow = ImportWorkflow(settings_store)
    result = workflow.run(excel_source, excel_target, provider_id="mock", mock_mode=True)
    assert result.public_materials_collected >= 2
    assert result.video_analyses_completed >= 1

    excel_repo = Repository(excel_target / "data" / "app.db")
    excel_repo.initialize()
    excel_review = excel_repo.save_hospital_review(
        HospitalReview(
            hospital_id="CSV-109",
            summary="엑셀로 등록되어 공개 자료·영상 분석까지 완료된 병원입니다.",
            planning_memo="영상 근거 기반 Q&A 콘텐츠 확대",
            review_status="approved",
            excluded_channels=("https://instagram.com/mock-hospital",),
        )
    )
    excel_draft = build_hospital_proposal_draft(excel_repo, "CSV-109", review=excel_review)
    excel_saved = save_proposal_files(excel_target, "CSV-109", excel_draft.markdown)
    assert excel_saved.markdown_path.is_file()
    assert excel_saved.docx_path is not None and excel_saved.docx_path.is_file()
    assert "엑셀로 등록되어 공개 자료·영상 분석까지 완료된 병원입니다." in excel_draft.markdown
    assert "영상 근거 기반 Q&A 콘텐츠 확대" in excel_draft.markdown
    assert "&t=18s" in excel_draft.markdown
    assert "https://instagram.com/mock-hospital" not in excel_draft.markdown
    excel_repo.close()
