from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlsplit

from .diff import compare_hospital
from .domain import Channel, Hospital
from .providers import ProviderRequestError
from .repository import Repository


PLATFORM_DOMAINS = {
    "네이버 블로그": ("blog.naver.com",),
    "인스타그램": ("instagram.com",),
    "유튜브": ("youtube.com", "youtu.be"),
    "스레드": ("threads.net", "threads.com"),
    "페이스북": ("facebook.com",),
    "카카오톡 채널": ("pf.kakao.com",),
    "틱톡": ("tiktok.com",),
}
PLATFORMS = ("홈페이지", *PLATFORM_DOMAINS)

UNCERTAIN_CONFIDENCE_THRESHOLD = 0.7

SEARCH_STATUS_FOUND = "found"
SEARCH_STATUS_UNCERTAIN = "uncertain"
SEARCH_STATUS_NOT_FOUND = "not_found"
SEARCH_STATUS_ACCESS_RESTRICTED = "access_restricted"
SEARCH_STATUS_FAILED = "failed"
SEARCH_STATUS_CANCELLED = "cancelled"

SEARCH_STATUS_LABELS = {
    SEARCH_STATUS_FOUND: "후보 발견",
    SEARCH_STATUS_UNCERTAIN: "불확실 후보 확인 필요",
    SEARCH_STATUS_NOT_FOUND: "미발견",
    SEARCH_STATUS_ACCESS_RESTRICTED: "접근 제한",
    SEARCH_STATUS_FAILED: "검색 실패",
    SEARCH_STATUS_CANCELLED: "검색 취소",
}

_CLI_OR_PROVIDER_ERROR_MARKERS = (
    "cli",
    "사용량 한도",
    "응답 시간",
    "실행할 수 없",
    "지원하지 않",
    "응답 형식",
)

_ACCESS_RESTRICTION_MARKERS = (
    "접근 제한",
    "접근이 제한",
    "접근할 수 없",
    "로그인 필요",
    "로그인 벽",
    "비공개 계정",
    "access_restricted",
    "access restricted",
    "access denied",
    "forbidden",
    "http 403",
    " 403",
    "login wall",
    "login required",
    "private account",
    "robots.txt",
    "captcha",
    "차단",
)


@dataclass(frozen=True)
class ChannelCandidate:
    platform: str
    channel_name: str
    url: str
    evidence: str
    confidence: float
    id: int = 0
    hospital_id: str = ""
    status: str = "pending"
    uncertain: bool = False

    @property
    def needs_confirmation(self) -> bool:
        return self.uncertain or self.confidence < UNCERTAIN_CONFIDENCE_THRESHOLD


@dataclass(frozen=True)
class DiscoveredPost:
    platform: str
    title: str
    url: str
    published_at: date | None
    summary: str
    channel_url: str


@dataclass(frozen=True)
class AccessRestriction:
    platform: str
    reason: str
    url: str = ""


@dataclass(frozen=True)
class ChannelSearchResult:
    status: str
    candidates: tuple[ChannelCandidate, ...] = ()
    restrictions: tuple[AccessRestriction, ...] = ()
    message: str = ""
    discarded_count: int = 0

    @property
    def status_label(self) -> str:
        return SEARCH_STATUS_LABELS.get(self.status, self.status)

    @property
    def uncertain_candidates(self) -> tuple[ChannelCandidate, ...]:
        return tuple(candidate for candidate in self.candidates if candidate.needs_confirmation)

    @property
    def confident_candidates(self) -> tuple[ChannelCandidate, ...]:
        return tuple(candidate for candidate in self.candidates if not candidate.needs_confirmation)


@dataclass(frozen=True)
class HospitalMatchResult:
    exact_match: Hospital | None
    same_name_hospitals: tuple[Hospital, ...]
    needs_location_disambiguation: bool


@dataclass(frozen=True)
class HospitalRegistrationResult:
    hospital: Hospital
    created: bool
    registered_channel_count: int = 0
    pending_candidate_count: int = 0
    added_channel_count: int = 0
    existing_channel_count: int = 0


@dataclass(frozen=True)
class CandidateComparison:
    candidate: ChannelCandidate
    is_existing: bool
    existing_channel: Channel | None = None


@dataclass(frozen=True)
class ChannelSearchComparison:
    items: tuple[CandidateComparison, ...]
    unmatched_existing_channels: tuple[Channel, ...]

    @property
    def new_candidates(self) -> tuple[ChannelCandidate, ...]:
        return tuple(item.candidate for item in self.items if not item.is_existing)

    @property
    def existing_candidates(self) -> tuple[ChannelCandidate, ...]:
        return tuple(item.candidate for item in self.items if item.is_existing)


def _extract_json_object(response: str) -> dict:
    payload = response.strip()
    fenced_json = re.search(r"```(?:json)?\s*(.*?)\s*(?:```|$)", payload, re.DOTALL | re.IGNORECASE)
    if fenced_json:
        payload = fenced_json.group(1)
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        for start, char in enumerate(payload):
            if char == "{":
                try:
                    data, _ = decoder.raw_decode(payload[start:])
                    break
                except json.JSONDecodeError:
                    continue
        else:
            raise
    if not isinstance(data, dict):
        raise TypeError("JSON object expected")
    return data


def _row_is_uncertain(row: dict) -> bool:
    if bool(row.get("uncertain")) or bool(row.get("needs_review")):
        return True
    marker = str(row.get("verification_status") or row.get("status") or "").strip().lower()
    return marker in {"uncertain", "needs_review", "pending_review", "unconfirmed", "확인 필요", "불확실"}


def _parse_restrictions(data: dict) -> list[AccessRestriction]:
    raw = data.get("restricted_platforms")
    if raw is None and isinstance(data.get("access_restricted"), list):
        raw = data.get("access_restricted")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise TypeError("restricted_platforms must be a list")
    restrictions: list[AccessRestriction] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            restrictions.append(AccessRestriction(item.strip(), "접근이 제한되었습니다."))
        elif isinstance(item, dict):
            platform = str(item.get("platform") or "").strip() or "외부 페이지"
            reason = str(item.get("reason") or item.get("message") or "").strip() or "접근이 제한되었습니다."
            url = str(item.get("url") or "").strip()
            restrictions.append(AccessRestriction(platform, reason, url))
    return restrictions


def _is_access_restriction_error(message: str) -> bool:
    lowered = message.casefold()
    if any(marker in lowered for marker in _CLI_OR_PROVIDER_ERROR_MARKERS):
        return False
    return any(marker in lowered for marker in _ACCESS_RESTRICTION_MARKERS)


def parse_discovery_response(response: str) -> tuple[list[ChannelCandidate], list[DiscoveredPost], int]:
    try:
        data = _extract_json_object(response)
        channels: list[ChannelCandidate] = []
        posts: list[DiscoveredPost] = []
        discarded = 0
        raw_channels = data.get("channels", [])
        raw_posts = data.get("posts", [])
        if not isinstance(raw_channels, list) or not isinstance(raw_posts, list):
            raise TypeError
        for row in raw_channels:
            try:
                if not isinstance(row, dict):
                    raise TypeError
                channels.append(validate_candidate(ChannelCandidate(
                    str(row["platform"]), str(row["channel_name"]), str(row["url"]),
                    str(row["evidence"]), float(row["confidence"]),
                    uncertain=_row_is_uncertain(row),
                )))
            except (KeyError, TypeError, ValueError, OverflowError):
                discarded += 1
        for row in raw_posts:
            try:
                if not isinstance(row, dict):
                    raise TypeError
                platform = str(row["platform"])
                if platform not in PLATFORM_DOMAINS:
                    raise ValueError
                channel_url = str(row["channel_url"])
                channel = next((item for item in channels if item.url == channel_url and item.platform == platform), None)
                if channel is None:
                    raise ValueError
                parsed = urlsplit(str(row["url"]).strip())
                host = parsed.hostname.lower().rstrip(".") if parsed.hostname else ""
                if parsed.scheme not in {"http", "https"} or not any(
                    host == domain or host.endswith("." + domain) for domain in PLATFORM_DOMAINS[platform]
                ) or parsed.username or parsed.password:
                    raise ValueError
                title, summary = str(row["title"]).strip(), str(row["summary"]).strip()
                if not title or not summary:
                    raise ValueError
                published = date.fromisoformat(str(row["published_at"])) if row.get("published_at") else None
                posts.append(DiscoveredPost(platform, title, parsed.geturl(), published, summary, channel_url))
            except (KeyError, TypeError, ValueError, OverflowError):
                discarded += 1
        return channels, posts[:5], discarded + max(0, len(posts) - 5)
    except (json.JSONDecodeError, TypeError, ValueError):
        raise ProviderRequestError("채널·게시물 검색 응답 형식이 올바르지 않습니다.") from None


def validate_candidate(candidate: ChannelCandidate) -> ChannelCandidate:
    if candidate.platform not in PLATFORMS:
        raise ValueError("지원하지 않는 채널입니다")
    parsed = urlsplit(candidate.url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("URL 형식이 올바르지 않습니다")
    if candidate.platform == "홈페이지":
        if parsed.scheme != "https":
            raise ValueError("홈페이지 URL은 https여야 합니다")
    else:
        host = parsed.hostname.lower().rstrip(".")
        domains = PLATFORM_DOMAINS[candidate.platform]
        if not any(host == domain or host.endswith("." + domain) for domain in domains):
            raise ValueError("채널 플랫폼과 URL 도메인이 일치하지 않습니다")
    if not candidate.channel_name.strip() or not candidate.evidence.strip():
        raise ValueError("채널 이름과 근거가 필요합니다")
    if not 0 <= candidate.confidence <= 1:
        raise ValueError("확신도는 0과 1 사이여야 합니다")
    return ChannelCandidate(
        candidate.platform,
        candidate.channel_name.strip(),
        candidate.url.strip(),
        candidate.evidence.strip(),
        candidate.confidence,
        candidate.id,
        candidate.hospital_id,
        candidate.status,
        candidate.uncertain,
    )


class ChannelDiscoveryService:
    def __init__(self, repository: Repository):
        self.repository = repository

    def save_candidates(self, hospital_id: str, candidates: list[ChannelCandidate]) -> list[ChannelCandidate]:
        saved = []
        for candidate in candidates:
            candidate = validate_candidate(candidate)
            candidate_id = self.repository.save_channel_candidate(
                hospital_id, candidate.platform, candidate.channel_name, candidate.url,
                candidate.evidence, candidate.confidence,
            )
            if candidate_id is not None:
                saved.append(ChannelCandidate(
                    candidate.platform, candidate.channel_name, candidate.url,
                    candidate.evidence, candidate.confidence, candidate_id,
                    hospital_id, "pending", candidate.uncertain,
                ))
        return saved

    def list_candidates(self, hospital_id: str, status: str | None = None) -> list[ChannelCandidate]:
        return [ChannelCandidate(row["platform"], row["channel_name"], row["url"], row["evidence"],
                                 row["confidence"], row["id"], row["hospital_id"], row["status"])
                for row in self.repository.list_channel_candidates(hospital_id, status)]

    def approve(self, candidate_id: int) -> None:
        row = self.repository.connection.execute(
            "SELECT * FROM channel_candidates WHERE id=?", (candidate_id,)
        ).fetchone()
        if row is None or row["status"] != "pending":
            raise ValueError("승인 대기 중인 후보를 찾을 수 없습니다")
        with self.repository.transaction():
            self.repository.add_channel(Channel(row["hospital_id"], row["platform"],
                                                row["channel_name"], row["url"]))
            if not self.repository.set_channel_candidate_status(candidate_id, "approved"):
                raise ValueError("후보 상태가 변경되어 승인할 수 없습니다")

    def reject(self, candidate_id: int) -> None:
        if not self.repository.set_channel_candidate_status(candidate_id, "rejected"):
            raise ValueError("거절할 대기 후보를 찾을 수 없습니다")


def parse_candidates(response: str) -> list[ChannelCandidate]:
    try:
        data = _extract_json_object(response)
        rows = data["channels"]
        if not isinstance(rows, list):
            raise TypeError
        candidates = []
        for row in rows:
            if not isinstance(row, dict):
                raise TypeError
            candidates.append(validate_candidate(ChannelCandidate(
                str(row["platform"]), str(row["channel_name"]), str(row["url"]),
                str(row["evidence"]), float(row["confidence"]),
                uncertain=_row_is_uncertain(row),
            )))
        return candidates
    except (json.JSONDecodeError, KeyError, TypeError, ValueError, OverflowError):
        raise ProviderRequestError("채널 검색 응답 형식이 올바르지 않거나 허용되지 않는 URL이 포함되어 있습니다.") from None


def parse_search_result(response: str) -> ChannelSearchResult:
    try:
        data = _extract_json_object(response)
        raw_status = str(data.get("status") or "").strip().lower()
        message = str(data.get("message") or data.get("reason") or "").strip()
        restrictions = _parse_restrictions(data)

        if "channels" in data:
            raw_channels = data["channels"]
            if not isinstance(raw_channels, list):
                raise TypeError("channels must be a list")
        elif raw_status in {SEARCH_STATUS_NOT_FOUND, SEARCH_STATUS_ACCESS_RESTRICTED, SEARCH_STATUS_FAILED} or restrictions:
            raw_channels = []
        else:
            raise KeyError("channels")

        candidates: list[ChannelCandidate] = []
        discarded = 0
        for row in raw_channels:
            try:
                if not isinstance(row, dict):
                    raise TypeError
                candidates.append(validate_candidate(ChannelCandidate(
                    str(row["platform"]),
                    str(row["channel_name"]),
                    str(row["url"]),
                    str(row["evidence"]),
                    float(row["confidence"]),
                    uncertain=_row_is_uncertain(row),
                )))
            except (KeyError, TypeError, ValueError, OverflowError):
                discarded += 1
    except (json.JSONDecodeError, KeyError, TypeError, ValueError, OverflowError):
        raise ProviderRequestError("채널 검색 응답 형식이 올바르지 않습니다.") from None

    if raw_status == SEARCH_STATUS_FAILED:
        return ChannelSearchResult(
            SEARCH_STATUS_FAILED,
            tuple(candidates),
            tuple(restrictions),
            message or "온라인 채널을 검색하지 못했습니다.",
            discarded,
        )

    if candidates:
        all_uncertain = all(candidate.needs_confirmation for candidate in candidates)
        resolved = SEARCH_STATUS_UNCERTAIN if all_uncertain else SEARCH_STATUS_FOUND
        return ChannelSearchResult(resolved, tuple(candidates), tuple(restrictions), message, discarded)

    if raw_status == SEARCH_STATUS_ACCESS_RESTRICTED or restrictions:
        return ChannelSearchResult(
            SEARCH_STATUS_ACCESS_RESTRICTED,
            (),
            tuple(restrictions),
            message or "로그인 필요 또는 접근 제한으로 공식 채널을 확인하지 못했습니다.",
            discarded,
        )

    if discarded > 0 and raw_status != SEARCH_STATUS_NOT_FOUND:
        return ChannelSearchResult(
            SEARCH_STATUS_FAILED,
            (),
            tuple(restrictions),
            message or "채널 검색 응답에 허용되지 않는 URL이나 형식이 포함되어 있습니다.",
            discarded,
        )

    return ChannelSearchResult(
        SEARCH_STATUS_NOT_FOUND,
        (),
        tuple(restrictions),
        message or "확인할 수 있는 공식 홈페이지·SNS 후보를 찾지 못했습니다.",
        discarded,
    )


def find_hospital_channels(provider: object, hospital: Hospital) -> list[ChannelCandidate]:
    discover = getattr(provider, "discover_channels", None)
    if not callable(discover):
        raise ProviderRequestError("이 제공자는 채널 찾기를 지원하지 않습니다.")
    return parse_candidates(discover(hospital))


def search_hospital_channels(provider: object, hospital: Hospital) -> ChannelSearchResult:
    discover = getattr(provider, "discover_channels", None)
    if not callable(discover):
        return ChannelSearchResult(
            SEARCH_STATUS_FAILED,
            message="이 제공자는 채널 찾기를 지원하지 않습니다.",
        )
    try:
        raw_response = discover(hospital)
        return parse_search_result(raw_response)
    except ProviderRequestError as exc:
        detail = str(exc)
        if _is_access_restriction_error(detail):
            return ChannelSearchResult(SEARCH_STATUS_ACCESS_RESTRICTED, message=detail)
        return ChannelSearchResult(SEARCH_STATUS_FAILED, message=detail)
    except (OSError, TimeoutError):
        return ChannelSearchResult(
            SEARCH_STATUS_FAILED,
            message="온라인 채널을 검색하지 못했습니다. 잠시 후 다시 시도해 주세요.",
        )


def _normalize_text(value: str | None) -> str:
    return " ".join((value or "").split()).casefold()


def normalize_channel_url(url: str) -> str:
    raw = url.strip()
    parsed = urlsplit(raw)
    if not parsed.scheme or not parsed.hostname:
        return raw.rstrip("/").casefold()
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    port = parsed.port
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = host if (port is None or default_port) else f"{host}:{port}"
    path = parsed.path.rstrip("/")
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{scheme}://{netloc}{path}{query}"


def compare_candidates_with_existing(
    candidates: Sequence[ChannelCandidate],
    existing_channels: Sequence[Channel],
) -> ChannelSearchComparison:
    existing_by_url: dict[str, Channel] = {}
    for channel in existing_channels:
        key = normalize_channel_url(channel.url)
        existing_by_url.setdefault(key, channel)

    matched_keys: set[str] = set()
    items: list[CandidateComparison] = []
    for candidate in candidates:
        key = normalize_channel_url(candidate.url)
        matched = existing_by_url.get(key)
        if matched is not None:
            matched_keys.add(key)
            items.append(CandidateComparison(candidate=candidate, is_existing=True, existing_channel=matched))
        else:
            items.append(CandidateComparison(candidate=candidate, is_existing=False, existing_channel=None))

    unmatched = tuple(
        channel
        for channel in existing_channels
        if normalize_channel_url(channel.url) not in matched_keys
    )
    return ChannelSearchComparison(items=tuple(items), unmatched_existing_channels=unmatched)


def _clean_optional_text(value: str | None) -> str | None:
    cleaned = " ".join((value or "").split())
    return cleaned or None


def match_existing_hospitals(
    repository: Repository,
    hospital_name: str,
    region: str | None = None,
    address: str | None = None,
) -> HospitalMatchResult:
    norm_name = _normalize_text(hospital_name)
    if not norm_name:
        return HospitalMatchResult(None, (), False)
    same_name = tuple(
        hospital for hospital in repository.list_hospitals()
        if _normalize_text(hospital.hospital_name) == norm_name
    )
    if not same_name:
        return HospitalMatchResult(None, (), False)

    in_region = _normalize_text(region)
    in_address = _normalize_text(address)

    exact_candidates: list[Hospital] = []
    if in_address:
        for hospital in same_name:
            st_address = _normalize_text(hospital.address)
            st_region = _normalize_text(hospital.region)
            if st_address == in_address and (not in_region or not st_region or in_region == st_region):
                exact_candidates.append(hospital)
        if not exact_candidates and in_region:
            region_without_address = [
                hospital for hospital in same_name
                if _normalize_text(hospital.region) == in_region and not _normalize_text(hospital.address)
            ]
            if len(region_without_address) == 1:
                exact_candidates.extend(region_without_address)
    elif in_region:
        region_matches = [
            hospital for hospital in same_name
            if _normalize_text(hospital.region) == in_region
        ]
        if len(region_matches) == 1:
            exact_candidates.append(region_matches[0])
        elif len(region_matches) > 1:
            return HospitalMatchResult(None, same_name, True)
    else:
        if len(same_name) == 1 and not _normalize_text(same_name[0].region) and not _normalize_text(same_name[0].address):
            exact_candidates.append(same_name[0])
        else:
            return HospitalMatchResult(None, same_name, True)

    exact_match = exact_candidates[0] if len(exact_candidates) == 1 else None
    needs_disambiguation = len(exact_candidates) > 1
    return HospitalMatchResult(exact_match, same_name, needs_disambiguation)


def generate_manual_hospital_id(
    repository: Repository,
    hospital_name: str,
    region: str | None = None,
    address: str | None = None,
) -> str:
    key = "|".join((_normalize_text(hospital_name), _normalize_text(region), _normalize_text(address)))
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8].upper()
    base_id = f"MANUAL-{digest}"
    candidate_id = base_id
    suffix = 2
    while repository.get_hospital(candidate_id) is not None:
        candidate_id = f"{base_id}-{suffix}"
        suffix += 1
    return candidate_id


def register_hospital_with_channels(
    repository: Repository,
    *,
    hospital_name: str,
    region: str | None = None,
    address: str | None = None,
    existing_hospital_id: str | None = None,
    force_new: bool = False,
    confirmed_channels: Sequence[ChannelCandidate] = (),
    pending_candidates: Sequence[ChannelCandidate] = (),
) -> HospitalRegistrationResult:
    clean_name = _clean_optional_text(hospital_name)
    if not clean_name:
        raise ValueError("병원명을 입력해 주세요.")
    clean_region = _clean_optional_text(region)
    clean_address = _clean_optional_text(address)

    validated_confirmed = [validate_candidate(candidate) for candidate in confirmed_channels]
    validated_pending = [validate_candidate(candidate) for candidate in pending_candidates]

    with repository.transaction():
        created = False
        if existing_hospital_id:
            stored = repository.get_hospital(existing_hospital_id)
            if stored is None:
                raise ValueError("선택한 기존 병원을 찾을 수 없습니다.")
            target_hospital = Hospital(
                hospital_id=stored.hospital_id,
                hospital_name=clean_name,
                region=clean_region if clean_region is not None else stored.region,
                contract_date=stored.contract_date,
                source_updated_at=stored.source_updated_at,
                address=clean_address if clean_address is not None else stored.address,
            )
            changes = compare_hospital(target_hospital, stored)
            if changes:
                repository.upsert_hospital(target_hospital)
                for change in changes:
                    repository.record_change(change)
        else:
            match = match_existing_hospitals(repository, clean_name, clean_region, clean_address)
            if match.needs_location_disambiguation:
                raise ValueError(
                    "동명 병원이 이미 등록되어 있습니다. 지점을 구분할 수 있도록 지역·주소를 입력하거나 기존 병원을 선택해 주세요."
                )
            same_location_as_exact = (
                match.exact_match is not None
                and _normalize_text(match.exact_match.region) == _normalize_text(clean_region)
                and _normalize_text(match.exact_match.address) == _normalize_text(clean_address)
            )
            if match.exact_match is not None and (not force_new or same_location_as_exact):
                stored = match.exact_match
                target_hospital = Hospital(
                    hospital_id=stored.hospital_id,
                    hospital_name=clean_name,
                    region=clean_region if clean_region is not None else stored.region,
                    contract_date=stored.contract_date,
                    source_updated_at=stored.source_updated_at,
                    address=clean_address if clean_address is not None else stored.address,
                )
                changes = compare_hospital(target_hospital, stored)
                if changes:
                    repository.upsert_hospital(target_hospital)
                    for change in changes:
                        repository.record_change(change)
            else:
                hospital_id = generate_manual_hospital_id(repository, clean_name, clean_region, clean_address)
                target_hospital = Hospital(
                    hospital_id=hospital_id,
                    hospital_name=clean_name,
                    region=clean_region,
                    address=clean_address,
                )
                repository.upsert_hospital(target_hospital)
                created = True

        existing_channels = repository.list_channels(target_hospital.hospital_id)
        existing_channel_keys = {normalize_channel_url(channel.url) for channel in existing_channels}
        existing_pending_rows = repository.list_channel_candidates(target_hospital.hospital_id, "pending")
        existing_pending_by_key: dict[str, list[int]] = {}
        for row in existing_pending_rows:
            existing_pending_by_key.setdefault(normalize_channel_url(row["url"]), []).append(int(row["id"]))

        added_channels = 0
        existing_channel_matches = 0
        seen_confirmed_keys: set[str] = set()
        for candidate in validated_confirmed:
            key = normalize_channel_url(candidate.url)
            if key in seen_confirmed_keys:
                continue
            seen_confirmed_keys.add(key)
            if key in existing_channel_keys:
                existing_channel_matches += 1
            else:
                repository.add_channel(Channel(
                    target_hospital.hospital_id,
                    candidate.platform,
                    candidate.channel_name,
                    candidate.url,
                ))
                existing_channel_keys.add(key)
                added_channels += 1
            for candidate_id in existing_pending_by_key.pop(key, ()):
                repository.set_channel_candidate_status(candidate_id, "approved")

        pending_saved = 0
        if validated_pending:
            service = ChannelDiscoveryService(repository)
            unique_pending: list[ChannelCandidate] = []
            seen_pending_keys = set(existing_channel_keys) | set(existing_pending_by_key)
            for candidate in validated_pending:
                key = normalize_channel_url(candidate.url)
                if key in seen_pending_keys:
                    continue
                seen_pending_keys.add(key)
                unique_pending.append(candidate)
            if unique_pending:
                pending_saved = len(service.save_candidates(target_hospital.hospital_id, unique_pending))

    return HospitalRegistrationResult(
        hospital=target_hospital,
        created=created,
        registered_channel_count=added_channels,
        pending_candidate_count=pending_saved,
        added_channel_count=added_channels,
        existing_channel_count=existing_channel_matches,
    )
