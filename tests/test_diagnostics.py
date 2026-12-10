import faulthandler
import logging
import os
import sys
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6 import QtCore, QtWidgets

from hospital_marketing import diagnostics
from hospital_marketing.app import install_korean_translations
from hospital_marketing.settings import ProductKeyword, SettingsStore
from hospital_marketing.ui.main_window import MainWindow
from hospital_marketing.ui.product_keywords_dialog import ProductKeywordsDialog
from hospital_marketing.workflow import ImportWorkflow


@pytest.fixture
def isolated_logging(monkeypatch):
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    logger = diagnostics.get_logger()
    before = list(logger.handlers)
    yield logger
    for handler in list(logger.handlers):
        if handler not in before:
            logger.removeHandler(handler)
            handler.close()
    if diagnostics._crash_file is not None:
        faulthandler.disable()
        diagnostics._crash_file.close()
        diagnostics._crash_file = None
        faulthandler.enable()


def _flush(logger):
    for handler in logger.handlers:
        handler.flush()


def test_setup_logging_writes_app_log_and_enables_crash_log(tmp_path, isolated_logging):
    log_dir = diagnostics.setup_logging(tmp_path / "logs", install_qt_handler=False)

    _flush(isolated_logging)
    app_log = (log_dir / "app.log").read_text(encoding="utf-8")
    assert "앱 시작" in app_log
    assert (log_dir / "crash.log").exists()
    assert faulthandler.is_enabled()


def test_setup_logging_is_idempotent(tmp_path, isolated_logging):
    diagnostics.setup_logging(tmp_path, install_qt_handler=False)
    diagnostics.setup_logging(tmp_path, install_qt_handler=False)

    file_handlers = [h for h in isolated_logging.handlers if isinstance(h, logging.FileHandler)
                     and h.baseFilename == str(tmp_path / "app.log")]
    assert len(file_handlers) == 1


def test_uncaught_exceptions_are_logged_without_secret_messages(tmp_path, isolated_logging):
    diagnostics.setup_logging(tmp_path, install_qt_handler=False)

    try:
        raise RuntimeError("provider failed with api_key=secret-main-value")
    except RuntimeError:
        sys.excepthook(*sys.exc_info())

    def fail():
        raise ValueError("thread failed with api_key=secret-thread-value")

    worker = threading.Thread(target=fail, name="worker-test")
    worker.start()
    worker.join()

    _flush(isolated_logging)
    text = (tmp_path / "app.log").read_text(encoding="utf-8")
    assert "RuntimeError" in text and "test_diagnostics.py" in text
    assert "worker-test" in text and "ValueError" in text
    assert "secret-main-value" not in text and "secret-thread-value" not in text


def test_import_failure_is_logged_without_secret(tmp_path, isolated_logging, monkeypatch):
    diagnostics.setup_logging(tmp_path, install_qt_handler=False)
    _app()
    monkeypatch.setattr(MainWindow, "_refresh_ai_status", lambda self: None)

    class SecretFailingWorkflow:
        def run(self, *args, **kwargs):
            raise RuntimeError("provider failed with api_key=secret-test-value")

    window = MainWindow(SettingsStore(tmp_path / "settings.json"), SecretFailingWorkflow())
    try:
        window.source_path_edit.setText(str(tmp_path / "source"))
        window.target_path_edit.setText(str(tmp_path / "target"))
        window.run_button.click()
        deadline = QtCore.QDeadlineTimer(5_000)
        while window._import_thread is not None and not deadline.hasExpired():
            _app().processEvents()
            QtCore.QThread.msleep(5)
        _app().processEvents()
    finally:
        window.close()

    _flush(isolated_logging)
    text = (tmp_path / "app.log").read_text(encoding="utf-8")
    assert "가져오기 처리 실패" in text and "RuntimeError" in text
    assert "secret-test-value" not in text


def test_large_crash_log_is_rotated(tmp_path, isolated_logging):
    crash_log = tmp_path / "crash.log"
    crash_log.write_bytes(b"x" * (diagnostics.CRASH_LOG_MAX_BYTES + 1))

    diagnostics.setup_logging(tmp_path, install_qt_handler=False)

    assert (tmp_path / "crash.log.1").exists()
    assert crash_log.stat().st_size < diagnostics.CRASH_LOG_MAX_BYTES


def _app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def test_path_edits_have_distinct_accessible_names(tmp_path, monkeypatch):
    _app()
    monkeypatch.setattr(MainWindow, "_refresh_ai_status", lambda self: None)
    store = SettingsStore(tmp_path / "settings.json")
    window = MainWindow(store, ImportWorkflow(store))
    try:
        assert window.source_path_edit.accessibleName() == "Source · 원본 폴더"
        assert window.target_path_edit.accessibleName() == "Target · 결과 저장"
        assert window.source_label.buddy() is window.source_path_edit
        assert window.target_label.buddy() is window.target_path_edit
    finally:
        window.close()
        window.deleteLater()


def test_product_keyword_dialog_buttons_are_korean():
    _app()
    dialog = ProductKeywordsDialog((ProductKeyword("피아모"),))
    texts = {button.text() for button in dialog.button_box.buttons()}
    assert texts == {"저장", "취소"}


def test_korean_qt_translation_loads():
    app = _app()
    before = set(app.findChildren(QtCore.QTranslator))
    try:
        assert install_korean_translations(app) is True
        assert QtCore.QCoreApplication.translate("QPlatformTheme", "Cancel") == "취소"
    finally:
        for translator in set(app.findChildren(QtCore.QTranslator)) - before:
            app.removeTranslator(translator)
            translator.deleteLater()
