from __future__ import annotations

import sys
from pathlib import Path

from PySide6 import QtCore, QtWidgets

from .diagnostics import get_logger, setup_logging
from .settings import SettingsStore
from .ui.gc_guard import install_main_thread_gc
from .ui.main_window import MainWindow
from .workflow import ImportWorkflow


def create_main_window(settings_store: SettingsStore | None = None) -> MainWindow:
    settings_store = settings_store or SettingsStore()
    return MainWindow(settings_store, ImportWorkflow(settings_store))


def install_korean_translations(application: QtWidgets.QApplication) -> bool:
    """Qt 표준 버튼(OK·Yes·No·Save·Cancel 등)을 한국어로 표시합니다."""
    import PySide6

    candidates = (
        QtCore.QLibraryInfo.path(QtCore.QLibraryInfo.LibraryPath.TranslationsPath),
        str(Path(PySide6.__file__).parent / "translations"),
    )
    translator = QtCore.QTranslator(application)
    for directory in candidates:
        if directory and translator.load("qtbase_ko", directory):
            application.installTranslator(translator)
            return True
    get_logger().warning("Qt 한국어 번역 파일(qtbase_ko.qm)을 찾지 못했습니다.")
    return False


def main() -> int:
    try:
        setup_logging()
    except OSError:
        pass  # 로그 폴더를 만들 수 없어도 앱은 실행합니다.
    application = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    application.setApplicationName("Hospital Marketing MVP")
    install_korean_translations(application)
    install_main_thread_gc(application)
    window = create_main_window()
    window.show()
    exit_code = application.exec()
    get_logger().info("앱 종료 (코드 %s)", exit_code)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
