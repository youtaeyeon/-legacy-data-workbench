import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtCore, QtWidgets

from hospital_marketing.ai.mock import MockProvider
from hospital_marketing.domain import Hospital
from hospital_marketing.settings import AppSettings, SettingsStore
from hospital_marketing.ui import main_window as main_window_module
from hospital_marketing.ui.hospital_channel_search_dialog import HospitalChannelSearchDialog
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


def test_mock_provider_finds_official_homepage_and_social_channels():
    from hospital_marketing.channel_discovery import find_hospital_channels

    candidates = find_hospital_channels(MockProvider(), Hospital("MANUAL-SEARCH", '목업 "병원"'))

    assert [candidate.platform for candidate in candidates] == ["홈페이지", "인스타그램", "유튜브"]
    assert candidates[0].url == "https://mock-hospital.example.test"
    assert candidates[1].url == "https://instagram.com/mock-hospital"


def test_hospital_channel_search_dialog_renders_candidates_without_saving_a_hospital():
    _app()
    dialog = HospitalChannelSearchDialog(MockProvider(), "목업 병원")

    dialog.start_search()
    _wait_for_search(dialog)

    assert not dialog._worker_thread or not dialog._worker_thread.isRunning()
    assert len(dialog.candidates) == 3
    assert dialog.table.rowCount() == 3
    assert dialog.table.item(0, 0).text() == "홈페이지"
    assert dialog.table.item(1, 2).text() == "https://instagram.com/mock-hospital"
    assert "후보 3개" in dialog.status_label.text()
    dialog.close()


def test_hospital_channel_search_dialog_requires_a_name():
    _app()
    dialog = HospitalChannelSearchDialog(MockProvider(), "")

    dialog.start_search()

    assert dialog.table.rowCount() == 0
    assert dialog.status_label.text() == "병원명을 입력해 주세요."
    dialog.close()


def test_main_window_opens_hospital_name_search_without_import_paths(tmp_path, monkeypatch):
    _app()
    settings = SettingsStore(tmp_path / "settings.json")
    settings.save(AppSettings(provider_id="mock", model_id="", mock_mode=True))
    opened = []

    class FakeDialog:
        def __init__(self, provider, hospital_name, *, parent=None):
            opened.append((provider, hospital_name, parent))
            self.candidates = (object(), object())

        def start_search(self):
            opened.append("started")

        def exec(self):
            opened.append("executed")
            return 0

    monkeypatch.setattr(main_window_module, "HospitalChannelSearchDialog", FakeDialog)
    window = MainWindow(settings, object())
    window.hospital_name_edit.setText("목업 병원")

    window.hospital_discovery_button.click()

    assert opened[0][1] == "목업 병원"
    assert isinstance(opened[0][0], MockProvider)
    assert opened[1:] == ["started", "executed"]
    assert "후보 2개" in window.status_label.text()
    window.close()
