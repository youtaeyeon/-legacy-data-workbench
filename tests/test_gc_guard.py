import gc
import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtCore, QtWidgets

from hospital_marketing.ui.gc_guard import MainThreadGarbageCollector


def _app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def test_guard_disables_automatic_gc_and_restores_on_stop():
    _app()
    gc.enable()
    collector = MainThreadGarbageCollector()
    try:
        assert not gc.isenabled()
        assert collector.timer.isActive()
    finally:
        collector.stop()
    assert gc.isenabled()
    assert not collector.timer.isActive()
    gc.disable()  # conftest가 테스트 중 자동 GC를 끈 상태를 유지합니다.


def test_cycles_created_in_worker_thread_are_collected_in_main_thread():
    _app()
    collected_in = []

    class Cycle:
        def __init__(self):
            self.me = self

        def __del__(self):
            collected_in.append(threading.current_thread() is threading.main_thread())

    collector = MainThreadGarbageCollector()
    try:
        def make_garbage():
            for _ in range(collector.threshold[0] + 50):
                Cycle()

        worker = threading.Thread(target=make_garbage)
        worker.start()
        worker.join()
        assert collected_in == []  # 작업 스레드에서는 수거되지 않음

        deadline = QtCore.QDeadlineTimer(3_000)
        while not collected_in and not deadline.hasExpired():
            _app().processEvents()
            QtCore.QThread.msleep(20)
        assert collected_in and all(collected_in)
    finally:
        collector.stop()
        gc.disable()
