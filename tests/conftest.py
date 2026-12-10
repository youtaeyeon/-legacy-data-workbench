import gc

import pytest


# 앱(hospital_marketing.ui.gc_guard)과 같은 원칙: 자동 GC가 가져오기·CLI 확인 스레드에서 돌며
# Qt 객체를 파괴하면 pytest 프로세스가 abort됩니다(종료 코드 3, 이슈 #75와 같은 증상).
# 테스트 중에는 자동 GC를 끄고 각 테스트가 끝날 때 메인 스레드에서만 수거합니다.
def pytest_sessionstart(session):
    gc.disable()


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item):
    gc.collect()


def pytest_sessionfinish(session, exitstatus):
    gc.enable()
