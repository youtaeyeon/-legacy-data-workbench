"""Python 가비지 컬렉션을 GUI 스레드에서만 실행합니다.

자동 GC는 메모리를 할당하던 아무 스레드에서나 돌 수 있습니다. 가져오기 작업(QThread)이나
CLI 확인 작업(QThreadPool) 스레드에서 GC가 돌면, 순환 참조로 남아 있던 Qt 객체가 그 스레드에서
파괴되고 Qt가 프로세스를 abort합니다(Windows 이벤트 로그: ucrtbase.dll, 0xc0000409).

그래서 자동 GC를 끄고, GUI 스레드의 타이머가 Python 기본 임계값을 기준으로 대신 수거합니다.
"""
from __future__ import annotations

import gc

from PySide6 import QtCore

DEFAULT_INTERVAL_MS = 500


class MainThreadGarbageCollector(QtCore.QObject):
    def __init__(self, parent: QtCore.QObject | None = None, *, interval_ms: int = DEFAULT_INTERVAL_MS):
        super().__init__(parent)
        self.threshold = gc.get_threshold()
        self._was_enabled = gc.isenabled()
        gc.disable()
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.check)
        self.timer.start(interval_ms)

    @QtCore.Slot()
    def check(self) -> int:
        """Python 기본 GC와 같은 세대 기준으로, 필요한 만큼만 수거합니다."""
        count0, count1, count2 = gc.get_count()
        threshold0, threshold1, threshold2 = self.threshold
        if count0 <= threshold0:
            return 0
        generation = 0
        if count1 > threshold1:
            generation = 1
            if count2 > threshold2:
                generation = 2
        return gc.collect(generation)

    def stop(self) -> None:
        self.timer.stop()
        gc.collect()
        if self._was_enabled:
            gc.enable()


def install_main_thread_gc(application: QtCore.QCoreApplication) -> MainThreadGarbageCollector:
    collector = MainThreadGarbageCollector(application)
    application.aboutToQuit.connect(collector.stop)
    return collector
