from datetime import date

import pytest

from hospital_marketing.channel_discovery import (
    ChannelCandidate,
    ChannelDiscoveryService,
    SEARCH_STATUS_ACCESS_RESTRICTED,
    SEARCH_STATUS_FAILED,
    SEARCH_STATUS_FOUND,
    SEARCH_STATUS_NOT_FOUND,
    SEARCH_STATUS_UNCERTAIN,
    parse_candidates,
    parse_search_result,
    search_hospital_channels,
    validate_candidate,
)
from hospital_marketing.domain import Hospital
from hospital_marketing.repository import Repository
from hospital_marketing.providers import ProviderRequestError


def test_candidate_url_validation_rejects_wrong_platform_and_non_http_schemes():
    valid = ChannelCandidate("홈페이지", "목업 병원", "https://clinic.example.test", "공식 사이트", 0.9)
    assert validate_candidate(valid) == valid
    valid_threads_net = ChannelCandidate("스레드", "목업 스레드", "https://www.threads.net/@mockclinic", "홈페이지 SNS 링크", 0.85)
    valid_threads_com = ChannelCandidate("스레드", "목업 스레드", "https://threads.com/@mockclinic", "홈페이지 SNS 링크", 0.85)
    assert validate_candidate(valid_threads_net) == valid_threads_net
    assert validate_candidate(valid_threads_com) == valid_threads_com

    with pytest.raises(ValueError, match="도메인"):
        validate_candidate(ChannelCandidate("인스타그램", "가짜", "https://example.test", "근거", 0.8))
    with pytest.raises(ValueError, match="도메인"):
        validate_candidate(ChannelCandidate("스레드", "가짜 스레드", "https://example.test/@mock", "근거", 0.8))
    with pytest.raises(ValueError, match="URL"):
        validate_candidate(ChannelCandidate("유튜브", "채널", "javascript:alert(1)", "근거", 0.8))
    with pytest.raises(ValueError, match="https"):
        validate_candidate(ChannelCandidate("홈페이지", "사이트", "http://clinic.example.test", "근거", 0.8))


def test_candidates_are_deduplicated_and_only_approval_registers_channel(tmp_path):
    repository = Repository(tmp_path / "app.db")
    repository.initialize()
    hospital = Hospital("MOCK-001", "목업 병원", "가상권역", date(2026, 1, 1))
    repository.upsert_hospital(hospital)
    service = ChannelDiscoveryService(repository)
    candidate = ChannelCandidate("유튜브", "목업 병원 채널", "https://youtube.com/@mock", "공식 소개", 0.75)

    first = service.save_candidates(hospital.hospital_id, [candidate, candidate])
    assert len(first) == 1
    assert service.list_candidates(hospital.hospital_id)[0].status == "pending"
    assert repository.list_channels(hospital.hospital_id) == []

    service.approve(first[0].id)
    assert len(repository.list_channels(hospital.hospital_id)) == 1
    assert service.list_candidates(hospital.hospital_id)[0].status == "approved"
    repository.close()


def test_invalid_response_is_friendly_and_rejection_never_registers_channel(tmp_path):
    with pytest.raises(ProviderRequestError, match="응답 형식"):
        parse_candidates('{"channels":[{"platform":"인스타그램","channel_name":"가짜","url":"https://not-instagram.test","evidence":"근거","confidence":0.7}]}')

    repository = Repository(tmp_path / "app.db")
    repository.initialize()
    hospital = Hospital("MOCK-002", "목업 병원 2", "가상권역")
    repository.upsert_hospital(hospital)
    service = ChannelDiscoveryService(repository)
    candidate = service.save_candidates(hospital.hospital_id, [
        ChannelCandidate("유튜브", "목업 채널", "https://youtu.be/mock", "가상 근거", 0.5)
    ])[0]
    service.reject(candidate.id)
    assert service.list_candidates(hospital.hospital_id)[0].status == "rejected"
    assert repository.list_channels(hospital.hospital_id) == []
    repository.close()


def test_parse_candidates_accepts_json_markdown_code_fence():
    response = '''```json
{"channels": [{"platform": "홈페이지", "channel_name": "목업 병원", "url": "https://clinic.example.test", "evidence": "공식 사이트", "confidence": 0.9}]}
```'''

    candidates = parse_candidates(response)

    assert len(candidates) == 1
    assert candidates[0].platform == "홈페이지"
    assert candidates[0].url == "https://clinic.example.test"


def test_parse_candidates_ignores_sources_after_unclosed_json_fence():
    response = '''```json
{"channels": [{"platform": "홈페이지", "channel_name": "목업 병원", "url": "https://clinic.example.test", "evidence": "공식 사이트", "confidence": 0.9}]}

Sources:
- [목업 기사](https://news.example.test/1)'''

    candidates = parse_candidates(response)

    assert len(candidates) == 1
    assert candidates[0].url == "https://clinic.example.test"


def test_parse_candidates_ignores_explanation_before_json_fence():
    response = '''검색 결과입니다.
```json
{"channels": [{"platform": "홈페이지", "channel_name": "목업 병원", "url": "https://clinic.example.test", "evidence": "공식 사이트", "confidence": 0.9}]}
```'''

    candidates = parse_candidates(response)

    assert len(candidates) == 1
    assert candidates[0].url == "https://clinic.example.test"


def test_parse_search_result_distinguishes_statuses_and_uncertain_candidates():
    found = parse_search_result('''{
      "status": "found",
      "channels": [
        {"platform": "홈페이지", "channel_name": "목업 병원", "url": "https://clinic.example.test", "evidence": "하단 주소·대표번호 일치", "confidence": 0.95},
        {"platform": "스레드", "channel_name": "목업 스레드", "url": "https://www.threads.net/@mock", "evidence": "유사 계정명만 일치", "confidence": 0.55, "uncertain": true}
      ]
    }''')
    assert found.status == SEARCH_STATUS_FOUND
    assert len(found.confident_candidates) == 1
    assert len(found.uncertain_candidates) == 1
    assert found.uncertain_candidates[0].platform == "스레드"

    uncertain_only = parse_search_result('''{
      "status": "uncertain",
      "channels": [
        {"platform": "스레드", "channel_name": "동명 추정 스레드", "url": "https://threads.com/@mock2", "evidence": "지점 주소 미표기", "confidence": 0.5}
      ]
    }''')
    assert uncertain_only.status == SEARCH_STATUS_UNCERTAIN
    assert uncertain_only.uncertain_candidates[0].needs_confirmation is True

    not_found = parse_search_result('{"status": "not_found", "channels": []}')
    assert not_found.status == SEARCH_STATUS_NOT_FOUND
    assert not_found.candidates == ()

    restricted = parse_search_result('''{
      "status": "access_restricted",
      "message": "로그인 필요로 공식 SNS 확인이 제한되었습니다.",
      "channels": [],
      "restricted_platforms": [
        {"platform": "인스타그램", "reason": "로그인 벽"},
        {"platform": "스레드", "reason": "접근 제한"}
      ]
    }''')
    assert restricted.status == SEARCH_STATUS_ACCESS_RESTRICTED
    assert [item.platform for item in restricted.restrictions] == ["인스타그램", "스레드"]


def test_search_hospital_channels_distinguishes_access_restriction_from_cli_failure():
    hospital = Hospital("MOCK-003", "목업 병원", "서울 강남구")

    class RestrictedProvider:
        def discover_channels(self, _hospital):
            raise ProviderRequestError("인스타그램 페이지 접근 제한(HTTP 403)으로 확인할 수 없습니다.")

    class CliAuthFailProvider:
        def discover_channels(self, _hospital):
            raise ProviderRequestError("claude CLI 로그인이 필요합니다. CLI에서 계정 로그인을 확인해 주세요.")

    class TimeoutProvider:
        def discover_channels(self, _hospital):
            raise TimeoutError("timed out")

    restricted_result = search_hospital_channels(RestrictedProvider(), hospital)
    cli_fail_result = search_hospital_channels(CliAuthFailProvider(), hospital)
    timeout_result = search_hospital_channels(TimeoutProvider(), hospital)

    assert restricted_result.status == SEARCH_STATUS_ACCESS_RESTRICTED
    assert cli_fail_result.status == SEARCH_STATUS_FAILED
    assert timeout_result.status == SEARCH_STATUS_FAILED
