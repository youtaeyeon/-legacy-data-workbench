"""앱 로그와 크래시 기록.

GUI(EXE) 빌드에는 콘솔이 없어서 예외와 Qt 경고가 사라집니다. 이 모듈은
`%APPDATA%\\hospital-marketing-mvp\\logs\\` 아래에 다음 두 파일을 남깁니다.

- ``app.log``: Python 예외, 처리 실패, Qt 경고·치명 오류 (회전 보관)
- ``crash.log``: 프로세스가 비정상 종료될 때 faulthandler가 남기는 해당 스레드의 스택

API 키나 원본 내용은 기록하지 않습니다. 호출하는 쪽에서 이미 정리된 메시지만 넘깁니다.
"""
from __future__ import annotations

import faulthandler
import logging
import platform
import sys
import threading
import traceback
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TextIO

from .settings import default_settings_path

LOGGER_NAME = "hospital_marketing"
APP_LOG_MAX_BYTES = 1_000_000
APP_LOG_BACKUPS = 3
CRASH_LOG_MAX_BYTES = 512_000
CRASH_LOG_NOTE = (
    "code 0x8001010d 등 COM 예외 기록은 Windows가 처리한 정상 동작일 수 있습니다. "
    "앱이 실제로 꺼졌을 때 마지막 기록을 확인하세요."
)

_crash_file: TextIO | None = None


def format_exception_safely(exc_type, exc_value, exc_traceback) -> str:  # noqa: ANN001
    """예외 종류와 코드 위치만 남깁니다.

    예외 메시지에는 API 키·프롬프트·원본 내용이 섞일 수 있으므로 기록하지 않습니다.
    """
    lines = [f"{getattr(exc_type, '__qualname__', exc_type)} (메시지는 보안상 기록하지 않음)"]
    # 소스 줄 내용도 문자열 리터럴을 담을 수 있어 파일·줄 번호·함수 이름만 남깁니다.
    lines.extend(
        f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}'
        for frame in traceback.extract_tb(exc_traceback)
    )
    cause = getattr(exc_value, "__cause__", None) or getattr(exc_value, "__context__", None)
    if cause is not None:
        lines.append(f"원인: {type(cause).__qualname__}")
    return "\n".join(lines)


def log_exception(logger: logging.Logger, level: int, message: str, exc: BaseException) -> None:
    logger.log(level, "%s\n%s", message, format_exception_safely(type(exc), exc, exc.__traceback__))


def default_log_dir() -> Path:
    return default_settings_path().parent / "logs"


def get_logger(name: str | None = None) -> logging.Logger:
    return logging.getLogger(LOGGER_NAME if not name else f"{LOGGER_NAME}.{name}")


def _rotate_crash_log(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size > CRASH_LOG_MAX_BYTES:
            path.replace(path.with_suffix(".log.1"))
    except OSError:
        pass


def _install_qt_message_handler(logger: logging.Logger) -> None:
    try:
        from PySide6 import QtCore
    except ImportError:  # pragma: no cover - PySide6는 필수 의존성
        return
    levels = {
        QtCore.QtMsgType.QtDebugMsg: logging.DEBUG,
        QtCore.QtMsgType.QtInfoMsg: logging.INFO,
        QtCore.QtMsgType.QtWarningMsg: logging.WARNING,
        QtCore.QtMsgType.QtCriticalMsg: logging.ERROR,
        QtCore.QtMsgType.QtFatalMsg: logging.CRITICAL,
    }

    def handler(mode, context, message):  # noqa: ANN001 - Qt 콜백 시그니처
        level = levels.get(mode, logging.WARNING)
        location = ""
        if context is not None and getattr(context, "file", None):
            location = f" ({context.file}:{context.line})"
        logger.log(level, "Qt: %s%s", message, location)
        if level >= logging.CRITICAL:
            for log_handler in logger.handlers:
                log_handler.flush()

    QtCore.qInstallMessageHandler(handler)


def setup_logging(log_dir: Path | None = None, *, install_qt_handler: bool = True) -> Path:
    """로그 파일과 크래시 기록을 켭니다. 여러 번 호출해도 핸들러를 중복으로 붙이지 않습니다."""
    global _crash_file
    log_dir = Path(log_dir) if log_dir is not None else default_log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = get_logger()
    logger.setLevel(logging.INFO)
    logger.propagate = False
    app_log = log_dir / "app.log"
    if not any(isinstance(h, RotatingFileHandler) and Path(h.baseFilename) == app_log for h in logger.handlers):
        file_handler = RotatingFileHandler(app_log, maxBytes=APP_LOG_MAX_BYTES, backupCount=APP_LOG_BACKUPS, encoding="utf-8")
        file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s"))
        logger.addHandler(file_handler)

    crash_log = log_dir / "crash.log"
    if _crash_file is None:
        _rotate_crash_log(crash_log)
        try:
            _crash_file = open(crash_log, "a", encoding="utf-8")
            _crash_file.write(f"\n=== 앱 시작 {datetime.now().isoformat(timespec='seconds')} · {CRASH_LOG_NOTE}\n")
            _crash_file.flush()
            # all_threads=False: Windows의 faulthandler는 COM이 처리하는 무해한 예외에도 호출되는데,
            # 이때 실행 중인 다른 스레드의 스택까지 읽으면 그 자체로 access violation이 날 수 있습니다.
            faulthandler.enable(_crash_file, all_threads=False)
        except OSError:
            _crash_file = None

    def excepthook(exc_type, exc_value, exc_traceback):  # noqa: ANN001
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_traceback)
            return
        logger.critical("처리되지 않은 예외\n%s", format_exception_safely(exc_type, exc_value, exc_traceback))

    def thread_excepthook(args):  # noqa: ANN001
        logger.critical(
            "스레드 %s에서 처리되지 않은 예외\n%s",
            getattr(args.thread, "name", "?"),
            format_exception_safely(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = excepthook
    threading.excepthook = thread_excepthook
    if install_qt_handler:
        _install_qt_message_handler(logger)

    from .version import APP_VERSION

    logger.info(
        "앱 시작 v%s · Python %s · %s · frozen=%s",
        APP_VERSION,
        platform.python_version(),
        platform.platform(),
        bool(getattr(sys, "frozen", False)),
    )
    return log_dir
