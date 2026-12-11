import json
import os
import socket
from datetime import date

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6 import QtCore, QtGui, QtWidgets

from hospital_marketing.ai.mock import MockProvider
from hospital_marketing.channel_discovery import (
    ChannelCandidate,
    SEARCH_STATUS_ACCESS_RESTRICTED,
    SEARCH_STATUS_FAILED,
    SEARCH_STATUS_FOUND,
    SEARCH_STATUS_NOT_FOUND,
    SEARCH_STATUS_UNCERTAIN,
    find_hospital_channels,
    register_hospital_with_channels,
)
from hospital_marketing.domain import Hospital
from hospital_marketing.providers import ProviderRequestError
from hospital_marketing.repository import Repository
from hospital_marketing.settings import AppSettings, SettingsStore
from hospital_marketing.ui import main_window as main_window_module
from hospital_marketing.ui.hospital_channel_search_dialog import (
    DECISION_PENDING,
    DECISION_REGISTER,
    HospitalChannelSearchDialog,
)
from hospital_marketing.ui.main_window import MainWindow


_APP = None


def _app():
    global _APP
    if _APP is None:
        _APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    return _APP


def _wait_for_search(dialog, timeout_ms=5_000):
    deadline = QtCore.QDeadlineTimer(timeout_ms)
    while dialog._worker_thread is not None and dialog._worker_thread.isRunning() and not deadline.hasExpired():
        _app().processEvents()
        QtCore.QThread.msleep(10)
    _app().processEvents()


def test_mock_provider_finds_official_homepage_youtube_instagram_and_threads():
    candidates = find_hospital_channels(
        MockProvider(),
        Hospital("MANUAL-SEARCH", '목업 "병원"', region="서울 강남구", address="서울특별시 강남구 테헤란로 101"),
    )

    assert [candidate.platform for candidate in candidates] == ["홈페이지", "유튜브", "인스타그램", "스레드"]
    assert candidates[0].url.startswith("https://mock-hospital-")
    assert "youtube.com/@" in candidates[1].url
    assert "instagram.com/" in candidates[2].url
    assert candidates[3].url.startswith("https://www.threads.net/@")
    assert all("서울 강남구" in candidate.evidence for candidate in candidates)


def test_mock_provider_distinguishes_same_name_hospitals_by_region_and_address():
    gangnam = find_hospital_channels(
        MockProvider(),
        Hospital("MANUAL-SEARCH", "목업피부과", region="서울 강남구", address="서울특별시 강남구 테헤란로 101"),
    )
    haeundae = find_hospital_channels(
        MockProvider(),
        Hospital("MANUAL-SEARCH", "목업피부과", region="부산 해운대구", address="부산광역시 해운대구 센텀남대로 20"),
    )

    assert {item.url for item in gangnam}.isdisjoint({item.url for item in haeundae})
    assert "서울 강남구" in gangnam[0].evidence
    assert "부산 해운대구" in haeundae[0].evidence


def test_direct_registration_distinguishes_same_name_branches_and_preserves_excel_hospital(tmp_path):
    repository = Repository(tmp_path / "app.db")
    repository.initialize()
    excel_hospital = Hospital("EXCEL-001", "목업피부과", region="서울 강남구", contract_date=date(2026, 10, 1))
    repository.upsert_hospital(excel_hospital)

    with pytest.raises(ValueError, match="동명 병원"):
        register_hospital_with_channels(repository, hospital_name="목업피부과")

    busan = register_hospital_with_channels(
        repository,
        hospital_name="목업피부과",
        region="부산 해운대구",
        address="부산광역시 해운대구 센텀남대로 20",
        confirmed_channels=[
            ChannelCandidate("스레드", "목업피부과 해운대점", "https://www.threads.net/@mock_busan", "홈페이지 SNS 링크 일치", 0.9),
        ],
    )
    assert busan.created is True
    assert busan.hospital.hospital_id != "EXCEL-001"
    assert busan.hospital.address == "부산광역시 해운대구 센텀남대로 20"

    updated_excel = register_hospital_with_channels(
        repository,
        hospital_name="목업피부과",
        region="서울 강남구",
        address="서울특별시 강남구 테헤란로 101",
        confirmed_channels=[
            ChannelCandidate("홈페이지", "목업피부과 강남점", "https://mock-gangnam.example.test", "하단 주소·대표번호 일치", 0.95),
        ],
    )
    assert updated_excel.created is False
    assert updated_excel.hospital.hospital_id == "EXCEL-001"
    assert updated_excel.hospital.contract_date == date(2026, 10, 1)
    assert updated_excel.hospital.address == "서울특별시 강남구 테헤란로 101"

    hospitals = repository.list_hospitals()
    assert len(hospitals) == 2
    assert repository.list_channels("EXCEL-001")[0].url == "https://mock-gangnam.example.test"
    assert repository.list_channels(busan.hospital.hospital_id)[0].platform == "스레드"
    repository.close()


def test_hospital_channel_search_dialog_renders_channels_without_saving_until_confirmed(tmp_path):
    _app()
    target = tmp_path / "target"
    dialog = HospitalChannelSearchDialog(
        MockProvider(),
        "목업 병원",
        region="서울 강남구",
        address="서울특별시 강남구 테헤란로 101",
        target_dir=target,
        registered_products=(),
    )

    dialog.start_search()
    _wait_for_search(dialog)

    assert not dialog._worker_thread or not dialog._worker_thread.isRunning()
    assert dialog.search_result is not None
    assert dialog.search_result.status == SEARCH_STATUS_FOUND
    assert dialog.result_status_badge.text() == "후보 발견"
    assert len(dialog.candidates) == 4
    assert dialog.table.rowCount() == 4
    assert [dialog.table.item(row, 0).text() for row in range(4)] == ["홈페이지", "유튜브", "인스타그램", "스레드"]
    assert dialog.table.item(3, 2).text().startswith("https://www.threads.net/@")
    assert not (target / "data" / "app.db").exists()

    dialog.register_button.click()

    assert dialog.registration_result is not None
    assert dialog.registration_result.created is True
    assert dialog.registration_result.registered_channel_count == 4
    assert (target / "dashboard" / "index.html").is_file()
    assert (target / "exports" / "marketing.xlsx").is_file()
    hospital_id = dialog.registration_result.hospital.hospital_id
    wiki_text = (target / "wiki" / f"{hospital_id}.md").read_text(encoding="utf-8")
    assert "서울특별시 강남구 테헤란로 101" in wiki_text
    assert "스레드" in wiki_text

    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    assert len(repository.list_hospitals()) == 1
    assert [channel.platform for channel in repository.list_channels(hospital_id)] == [
        "홈페이지", "유튜브", "인스타그램", "스레드",
    ]
    repository.close()
    dialog.close()


def test_dialog_allows_operator_to_confirm_or_defer_uncertain_candidates(tmp_path):
    _app()
    target = tmp_path / "target"

    class UncertainMockProvider:
        def discover_channels(self, _hospital):
            return json.dumps({
                "status": "uncertain",
                "channels": [
                    {
                        "platform": "스레드",
                        "channel_name": "목업의원 추정 스레드",
                        "url": "https://threads.com/@mock_uncertain",
                        "evidence": "병원명 일치, 프로필 주소 미표기",
                        "confidence": 0.55,
                        "uncertain": True,
                    },
                    {
                        "platform": "인스타그램",
                        "channel_name": "목업의원 유사 계정",
                        "url": "https://instagram.com/mock_uncertain",
                        "evidence": "유사 이름 계정으로 담당자 확인 필요",
                        "confidence": 0.48,
                    },
                ],
            }, ensure_ascii=False)

    dialog = HospitalChannelSearchDialog(
        UncertainMockProvider(),
        "목업의원",
        region="경기 성남시",
        target_dir=target,
        registered_products=(),
    )
    dialog.start_search()
    _wait_for_search(dialog)

    assert dialog.search_result is not None
    assert dialog.search_result.status == SEARCH_STATUS_UNCERTAIN
    assert dialog.result_status_badge.text() == "불확실 후보 확인 필요"
    assert dialog.table.item(0, 5).text() == "불확실 · 확인 필요"
    assert dialog.table.item(1, 5).text() == "불확실 · 확인 필요"
    assert dialog.candidate_decision(0) == DECISION_PENDING
    assert dialog.candidate_decision(1) == DECISION_PENDING

    dialog.set_candidate_decision(0, DECISION_REGISTER)
    assert dialog.table.item(0, 5).text() == "담당자 확인 완료"

    dialog.register_button.click()

    assert dialog.registration_result is not None
    hospital_id = dialog.registration_result.hospital.hospital_id
    assert dialog.registration_result.registered_channel_count == 1
    assert dialog.registration_result.pending_candidate_count == 1

    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    registered = repository.list_channels(hospital_id)
    pending = repository.list_channel_candidates(hospital_id, "pending")
    assert [(item.platform, item.url) for item in registered] == [("스레드", "https://threads.com/@mock_uncertain")]
    assert [(item["platform"], item["url"]) for item in pending] == [("인스타그램", "https://instagram.com/mock_uncertain")]
    repository.close()
    dialog.close()


def test_dialog_distinguishes_not_found_access_restricted_and_search_failed(tmp_path):
    _app()
    target = tmp_path / "target"

    class NotFoundProvider:
        def discover_channels(self, _hospital):
            return json.dumps({"status": "not_found", "channels": []}, ensure_ascii=False)

    class RestrictedProvider:
        def discover_channels(self, _hospital):
            return json.dumps({
                "status": "access_restricted",
                "message": "로그인 벽으로 공식 SNS에 접근할 수 없습니다.",
                "channels": [],
                "restricted_platforms": [
                    {"platform": "인스타그램", "reason": "로그인 필요"},
                    {"platform": "스레드", "reason": "접근 제한"},
                ],
            }, ensure_ascii=False)

    class FailingProvider:
        def discover_channels(self, _hospital):
            raise ProviderRequestError("검색 서버 응답 시간이 초과됐습니다.")

    not_found_dialog = HospitalChannelSearchDialog(NotFoundProvider(), "미등록병원", target_dir=target)
    not_found_dialog.start_search()
    _wait_for_search(not_found_dialog)
    assert not_found_dialog.search_result.status == SEARCH_STATUS_NOT_FOUND
    assert not_found_dialog.result_status_badge.text() == "미발견"
    assert "미발견" in not_found_dialog.status_label.text()
    assert not not_found_dialog.restrictions_label.isVisible()
    not_found_dialog.close()

    restricted_dialog = HospitalChannelSearchDialog(
        RestrictedProvider(),
        "제한병원",
        region="서울 서초구",
        target_dir=target,
    )
    restricted_dialog.start_search()
    _wait_for_search(restricted_dialog)
    assert restricted_dialog.search_result.status == SEARCH_STATUS_ACCESS_RESTRICTED
    assert restricted_dialog.result_status_badge.text() == "접근 제한"
    assert "접근 제한" in restricted_dialog.status_label.text()
    assert not restricted_dialog.restrictions_label.isHidden()
    assert "인스타그램(로그인 필요)" in restricted_dialog.restrictions_label.text()
    assert "스레드(접근 제한)" in restricted_dialog.restrictions_label.text()
    # Even when SNS access is restricted, staff can still directly register the hospital.
    restricted_dialog.register_button.click()
    assert restricted_dialog.registration_result is not None
    assert restricted_dialog.registration_result.hospital.hospital_name == "제한병원"
    restricted_dialog.close()

    failed_dialog = HospitalChannelSearchDialog(FailingProvider(), "실패병원", target_dir=target)
    failed_dialog.start_search()
    _wait_for_search(failed_dialog)
    assert failed_dialog.search_result.status == SEARCH_STATUS_FAILED
    assert failed_dialog.result_status_badge.text() == "검색 실패"
    assert "검색 실패" in failed_dialog.status_label.text()
    failed_dialog.close()


def test_dialog_handles_same_name_branch_disambiguation_in_ui(tmp_path):
    _app()
    target = tmp_path / "target"
    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    repository.upsert_hospital(
        Hospital("MOCK-GANGNAM", "목업피부과", region="서울 강남구", address="서울특별시 강남구 테헤란로 101")
    )
    repository.close()

    dialog = HospitalChannelSearchDialog(MockProvider(), "목업피부과", target_dir=target)
    assert "동명 병원" in dialog.match_notice_label.text()
    dialog.register_button.click()
    assert dialog.registration_result is None
    assert "동명 병원" in dialog.status_label.text()

    dialog.region_edit.setText("부산 해운대구")
    dialog.address_edit.setText("부산광역시 해운대구 센텀남대로 20")
    dialog.start_search()
    _wait_for_search(dialog)
    dialog.register_button.click()

    assert dialog.registration_result is not None
    assert dialog.registration_result.created is True
    assert dialog.registration_result.hospital.hospital_id != "MOCK-GANGNAM"
    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    assert len(repository.list_hospitals()) == 2
    repository.close()
    dialog.close()


def test_hospital_channel_search_dialog_requires_a_name():
    _app()
    dialog = HospitalChannelSearchDialog(MockProvider(), "")

    dialog.start_search()

    assert dialog.table.rowCount() == 0
    assert dialog.status_label.text() == "병원명을 입력해 주세요."
    dialog.close()


def test_popup_direct_registration_works_without_excel_or_product_keywords(tmp_path):
    _app()
    target = tmp_path / "target"
    settings = SettingsStore(tmp_path / "settings.json")
    settings.save(AppSettings(
        source_dir=None,
        target_dir=target,
        provider_id="mock",
        model_id="",
        mock_mode=True,
        product_keywords=(),
    ))
    window = MainWindow(settings, object())
    assert not hasattr(window, "hospital_name_edit")
    assert not hasattr(window, "hospital_region_edit")
    assert not hasattr(window, "hospital_address_edit")
    assert not hasattr(window, "hospital_register_button")

    dialog = HospitalChannelSearchDialog(MockProvider(), "", target_dir=target, parent=window)
    dialog.hospital_name_edit.setText("직접등록의원")
    dialog.region_edit.setText("대전 서구")
    dialog.address_edit.setText("대전광역시 서구 둔산로 55")
    dialog.register_button.click()

    assert dialog.registration_result is not None
    assert "신규 등록 완료" in dialog.status_label.text()
    assert (target / "dashboard" / "index.html").is_file()
    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    hospitals = repository.list_hospitals()
    assert len(hospitals) == 1
    assert hospitals[0].hospital_name == "직접등록의원"
    assert hospitals[0].region == "대전 서구"
    assert hospitals[0].address == "대전광역시 서구 둔산로 55"
    repository.close()
    dialog.close()
    window.close()


def test_main_window_always_opens_discovery_popup_even_with_empty_hospital_info(tmp_path, monkeypatch):
    _app()
    target = tmp_path / "target"
    settings = SettingsStore(tmp_path / "settings.json")
    settings.save(AppSettings(provider_id="mock", model_id="", mock_mode=True, target_dir=target, product_keywords=()))
    opened = []

    class FakeDialog:
        def __init__(self, provider, hospital_name, *, region="", address="", target_dir=None, registered_products=(), parent=None):
            opened.append((provider, hospital_name, region, address, target_dir, registered_products, parent))
            self.hospital_name_edit = QtWidgets.QLineEdit("목업 병원")
            self.candidates = (object(), object())
            self.search_result = None
            self.registration_result = None

        def start_search(self):
            opened.append("started")

        def exec(self):
            opened.append("executed")
            return 0

    monkeypatch.setattr(main_window_module, "HospitalChannelSearchDialog", FakeDialog)
    window = MainWindow(settings, object())

    window.hospital_discovery_button.click()

    from hospital_marketing.ai.adapters.local_cli_provider import LocalCLIProvider

    assert isinstance(opened[0][0], LocalCLIProvider)
    assert opened[0][1:5] == ("", "", "", target)
    assert opened[1:] == ["executed"]
    assert "후보 2개" in window.status_label.text()
    window.close()


def test_popup_labels_and_inputs_stay_black_under_dark_system_palette():
    _app()
    dialog = HospitalChannelSearchDialog(MockProvider(), "목업 병원", region="서울 강남구", address="테헤란로 101")
    dark_palette = QtGui.QPalette(dialog.palette())
    dark_palette.setColor(QtGui.QPalette.ColorRole.WindowText, QtGui.QColor("white"))
    dark_palette.setColor(QtGui.QPalette.ColorRole.Text, QtGui.QColor("white"))
    dialog.setPalette(dark_palette)
    dialog.show()
    _app().processEvents()

    for label in (dialog.hospital_name_label, dialog.region_label, dialog.address_label):
        assert "color: #000000" in label.styleSheet()
        assert label.palette().color(label.foregroundRole()) == QtGui.QColor("black")
    for edit in (dialog.hospital_name_edit, dialog.region_edit, dialog.address_edit):
        assert "color: #000000" in edit.styleSheet()
        assert edit.palette().color(QtGui.QPalette.ColorRole.Text) == QtGui.QColor("black")
    dialog.close()


def test_search_progress_bar_prevents_duplicate_clicks_and_hides_on_success_failure_and_cancel(tmp_path):
    from threading import Event

    _app()
    target = tmp_path / "target"
    started = Event()
    release = Event()
    mode = {"behavior": "success", "calls": 0}

    class ControlledProvider:
        def discover_channels(self, _hospital):
            mode["calls"] += 1
            started.set()
            assert release.wait(5)
            if mode["behavior"] == "fail":
                raise ProviderRequestError("오프라인 목업 검색 실패")
            return json.dumps({
                "status": "found",
                "channels": [
                    {
                        "platform": "홈페이지",
                        "channel_name": "목업의원 공식 홈페이지",
                        "url": "https://controlled.example.test",
                        "evidence": "홈페이지 하단 주소 일치",
                        "confidence": 0.95,
                    },
                ],
            }, ensure_ascii=False)

    dialog = HospitalChannelSearchDialog(ControlledProvider(), "진행표시병원", target_dir=target)
    dialog.show()
    _app().processEvents()
    assert not dialog.search_progress.isVisible()
    assert not dialog.search_progress_label.isVisible()

    # 1) Success + duplicate-click guard while running
    dialog.search_button.click()
    assert started.wait(2)
    _app().processEvents()
    assert dialog.search_progress.isVisible()
    assert dialog.search_progress.minimum() == 0
    assert dialog.search_progress.maximum() == 0
    assert dialog.search_progress_label.isVisible()
    assert "검색 중" in dialog.search_progress_label.text()
    assert not dialog.search_button.isEnabled()
    dialog.start_search()
    dialog.search_button.click()
    assert mode["calls"] == 1
    release.set()
    _wait_for_search(dialog)
    assert not dialog.search_progress.isVisible()
    assert not dialog.search_progress_label.isVisible()
    assert dialog.search_button.isEnabled()
    assert dialog.search_result.status == SEARCH_STATUS_FOUND

    # 2) Failure hides progress bar
    started.clear()
    release.clear()
    mode["behavior"] = "fail"
    dialog.search_button.click()
    assert started.wait(2)
    _app().processEvents()
    assert dialog.search_progress.isVisible()
    release.set()
    _wait_for_search(dialog)
    assert not dialog.search_progress.isVisible()
    assert not dialog.search_progress_label.isVisible()
    assert dialog.search_result.status == SEARCH_STATUS_FAILED

    # 3) Cancel hides progress bar
    started.clear()
    release.clear()
    mode["behavior"] = "success"
    dialog.search_button.click()
    assert started.wait(2)
    _app().processEvents()
    assert dialog.search_progress.isVisible()
    dialog.cancel_button.click()
    release.set()
    _wait_for_search(dialog)
    assert not dialog.search_progress.isVisible()
    assert not dialog.search_progress_label.isVisible()
    assert dialog.result_status_badge.text() == "검색 취소"
    dialog.close()


def test_research_distinguishes_new_vs_existing_channels_and_avoids_duplicates(tmp_path):
    _app()
    target = tmp_path / "target"

    class FirstSearchProvider:
        def discover_channels(self, _hospital):
            return json.dumps({
                "status": "found",
                "channels": [
                    {
                        "platform": "홈페이지",
                        "channel_name": "재탐색의원 공식 홈페이지",
                        "url": "https://research-clinic.example.test/",
                        "evidence": "하단 주소 일치",
                        "confidence": 0.95,
                    },
                    {
                        "platform": "유튜브",
                        "channel_name": "재탐색의원 TV",
                        "url": "https://www.youtube.com/@research_clinic",
                        "evidence": "홈페이지 링크 일치",
                        "confidence": 0.92,
                    },
                ],
            }, ensure_ascii=False)

    first_dialog = HospitalChannelSearchDialog(
        FirstSearchProvider(),
        "재탐색의원",
        region="서울 강남구",
        address="서울특별시 강남구 테헤란로 202",
        target_dir=target,
    )
    first_dialog.start_search()
    _wait_for_search(first_dialog)
    first_dialog.register_button.click()
    original_id = first_dialog.registration_result.hospital.hospital_id
    first_dialog.close()

    class ReSearchProvider:
        def discover_channels(self, _hospital):
            return json.dumps({
                "status": "found",
                "channels": [
                    {
                        "platform": "홈페이지",
                        "channel_name": "재탐색의원 공식 홈페이지",
                        "url": "https://RESEARCH-CLINIC.EXAMPLE.TEST",
                        "evidence": "하단 주소 일치",
                        "confidence": 0.95,
                    },
                    {
                        "platform": "인스타그램",
                        "channel_name": "재탐색의원 공식 인스타그램",
                        "url": "https://instagram.com/research_clinic",
                        "evidence": "프로필 주소·대표번호 일치",
                        "confidence": 0.91,
                    },
                ],
            }, ensure_ascii=False)

    second_dialog = HospitalChannelSearchDialog(
        ReSearchProvider(),
        "재탐색의원",
        region="서울 강남구",
        target_dir=target,
    )
    second_dialog.start_search()
    _wait_for_search(second_dialog)

    # Search alone does not save into DB until confirmed.
    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    assert len(repository.list_hospitals()) == 1
    assert len(repository.list_channels(original_id)) == 2
    repository.close()

    assert second_dialog.table.item(0, 7).text() == "기존 채널"
    assert second_dialog.table.item(1, 7).text() == "새 채널"
    assert "새 채널 1개" in second_dialog.status_label.text()
    assert "기존 채널 1개" in second_dialog.status_label.text()
    assert not second_dialog.existing_channels_label.isHidden()

    # Confirming updates the same hospital, preserves existing channels without duplicates, and adds only the new one.
    second_dialog.register_button.click()
    assert second_dialog.registration_result is not None
    assert second_dialog.registration_result.created is False
    assert second_dialog.registration_result.hospital.hospital_id == original_id
    assert second_dialog.registration_result.added_channel_count == 1
    assert second_dialog.registration_result.existing_channel_count == 1

    # Confirming again adds zero duplicates.
    second_dialog.register_button.click()
    assert second_dialog.registration_result.added_channel_count == 0
    assert second_dialog.registration_result.existing_channel_count == 2

    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    assert len(repository.list_hospitals()) == 1
    channels = repository.list_channels(original_id)
    assert len(channels) == 3
    assert {channel.platform for channel in channels} == {"홈페이지", "유튜브", "인스타그램"}
    repository.close()
    second_dialog.close()


def test_research_failure_or_not_found_preserves_already_confirmed_channels(tmp_path):
    _app()
    target = tmp_path / "target"
    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    registration = register_hospital_with_channels(
        repository,
        hospital_name="보존의원",
        region="서울 서초구",
        confirmed_channels=[
            ChannelCandidate("홈페이지", "보존의원", "https://preserve.example.test", "공식 사이트", 0.95),
            ChannelCandidate("유튜브", "보존의원 TV", "https://youtube.com/@preserve", "홈페이지 링크", 0.9),
        ],
    )
    hospital_id = registration.hospital.hospital_id
    repository.close()

    class NotFoundProvider:
        def discover_channels(self, _hospital):
            return json.dumps({"status": "not_found", "channels": []}, ensure_ascii=False)

    class FailingProvider:
        def discover_channels(self, _hospital):
            raise ProviderRequestError("검색 실패 목업")

    for provider in (NotFoundProvider(), FailingProvider()):
        dialog = HospitalChannelSearchDialog(provider, "보존의원", region="서울 서초구", target_dir=target)
        dialog.start_search()
        _wait_for_search(dialog)
        assert "기존 확인 채널 2개" in dialog.status_label.text()
        dialog.register_button.click()
        dialog.close()

    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    assert len(repository.list_hospitals()) == 1
    assert len(repository.list_channels(hospital_id)) == 2
    repository.close()


def test_offline_mock_search_and_partial_restriction_never_touch_network(tmp_path, monkeypatch):
    def fail_network(*_args, **_kwargs):
        raise AssertionError("offline mock search must not access the network")

    monkeypatch.setattr(socket, "create_connection", fail_network)
    _app()
    target = tmp_path / "target"

    class PartialRestrictionProvider:
        def discover_channels(self, _hospital):
            return json.dumps({
                "status": "found",
                "channels": [
                    {
                        "platform": "홈페이지",
                        "channel_name": "부분제한의원 공식 홈페이지",
                        "url": "https://partial.example.test",
                        "evidence": "홈페이지 하단 주소·대표번호 일치",
                        "confidence": 0.92,
                    },
                ],
                "restricted_platforms": [
                    {"platform": "스레드", "reason": "로그인 필요"},
                ],
            }, ensure_ascii=False)

    dialog = HospitalChannelSearchDialog(
        PartialRestrictionProvider(),
        "부분제한의원",
        region="인천 연수구",
        target_dir=target,
    )
    dialog.start_search()
    _wait_for_search(dialog)

    assert dialog.search_result.status == SEARCH_STATUS_FOUND
    assert len(dialog.candidates) == 1
    assert not dialog.restrictions_label.isHidden()
    assert "스레드(로그인 필요)" in dialog.restrictions_label.text()
    dialog.close()
