from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Sequence
from typing import Callable

from .ai.registry import ProviderRegistry
from .ai.mock import MockProvider
from .credentials import CredentialStore
from .documents.conversion import convert_source_documents
from .documents.size_warnings import find_large_source_files, large_source_file_issue
from .domain import Channel, ContentItem, ContentScript
from .channel_discovery import ChannelDiscoveryService, parse_discovery_response
from .providers import ProviderRequestError, sanitize_provider_error_message
from .importer import ImportService
from .outputs.dashboard import refresh_dashboard
from .outputs.generate import OutputManifest, generate_outputs
from .outputs.scripts import missing_script_hospital_ids
from .public_content import (
    ANALYSIS_ACCESS_RESTRICTED,
    ANALYSIS_COMPLETED,
    ANALYSIS_FAILED,
    ANALYSIS_METADATA_ONLY,
    ANALYSIS_NOT_REQUESTED,
    ANALYSIS_PARTIAL,
    ANALYSIS_SCOPE_METADATA,
    COLLECTION_ACCESS_RESTRICTED,
    COLLECTION_FAILED,
    apply_video_analysis,
    parse_public_material_response,
    parse_video_analysis_response,
)
from .report import ImportReport
from .repository import INVESTIGATION_COMPLETED, Repository
from .settings import SettingsStore


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkflowResult:
    report: ImportReport
    outputs: OutputManifest
    classified_count: int
    needs_review_count: int
    channels_collected: int = 0
    posts_collected: int = 0
    channels_needing_review: int = 0
    channel_failures: int = 0
    channel_discarded: int = 0
    channel_failure_details: tuple[dict[str, str], ...] = ()
    channel_collection_skipped_reason: str = ""
    channel_collection_cancelled: bool = False
    cancelled_stage: str | None = None
    public_materials_collected: int = 0
    public_materials_discarded: int = 0
    video_analyses_completed: int = 0
    video_analyses_partial: int = 0
    video_analysis_failures: int = 0
    stage_durations: dict[str, float] = field(default_factory=dict)

    @property
    def timings(self) -> dict[str, float]:
        return self.stage_durations


@dataclass(frozen=True)
class WorkflowProgress:
    stage: str
    current: int
    total: int
    message: str
    percent: int


class ImportWorkflow:
    def __init__(
        self,
        settings_store: SettingsStore | None = None,
        *,
        repository_factory: Callable[[Path], Repository] = Repository,
        provider_registry: ProviderRegistry | None = None,
        credential_store: CredentialStore | None = None,
    ):
        self.settings_store = settings_store or SettingsStore()
        self.repository_factory = repository_factory
        self.provider_registry = provider_registry or ProviderRegistry()
        self.credential_store = credential_store or CredentialStore()

    def run(
        self,
        source_dir: Path,
        target_dir: Path,
        *,
        provider_id: str = "mock",
        model_id: str = "",
        mock_mode: bool = True,
        enabled_extensions: Sequence[str] | None = None,
        on_progress: Callable[[WorkflowProgress], None] | None = None,
        on_dashboard_ready: Callable[[Path], None] | None = None,
        cancel_event=None,
    ) -> WorkflowResult:
        source_dir = Path(source_dir)
        target_dir = Path(target_dir)
        settings = self.settings_store.load()
        last_percent = 0
        stage_durations: dict[str, float] = {}

        def report_progress(stage: str, current: int, total: int, message: str) -> None:
            nonlocal last_percent
            starts, ends = {"files": (0, 20), "channels": (20, 50), "classification": (50, 85), "outputs": (85, 100)}[stage]
            fraction = current / max(total, 1)
            percent = max(last_percent, round(starts + (ends - starts) * fraction))
            last_percent = percent
            if on_progress:
                on_progress(WorkflowProgress(stage, current, total, message, percent))

        if on_progress:
            on_progress(WorkflowProgress("files", 0, 1, "원본 파일 읽기·문서 변환", 0))
        extensions = tuple(enabled_extensions) if enabled_extensions is not None else settings.enabled_extensions
        large_source_files = find_large_source_files(
            source_dir,
            extensions,
            exclude_dir=target_dir,
        )
        repository = self.repository_factory(target_dir / "data" / "app.db")
        repository.initialize()
        report = None
        dashboard_dirty = True

        def refresh_current_dashboard() -> None:
            nonlocal dashboard_dirty
            try:
                refresh_dashboard(
                    repository,
                    target_dir,
                    import_report=report,
                )
                dashboard_dirty = False
            except OSError:
                if on_progress:
                    on_progress(WorkflowProgress("outputs", 0, 1, "대시보드 갱신에 실패했습니다.", last_percent))

        try:
            import_started = time.perf_counter()
            report = ImportService(repository).import_folder(
                source_dir,
                enabled_extensions=extensions,
                exclude_dir=target_dir,
                on_progress=lambda current, total, name: report_progress("files", current, total, f"원본 파일 읽기·문서 변환 · {current}/{total} · {name}"),
            )
            stage_durations["import_db"] = round(time.perf_counter() - import_started, 4)
            report.issues.extend(large_source_file_issue(item) for item in large_source_files)
            changed_hospital_ids = set(report.changed_hospital_ids)
            if settings.auto_collect_hospital_channels:
                for hospital_id in report.source_hospital_ids:
                    _state, state_changed = repository.ensure_hospital_investigation(
                        hospital_id,
                    )
                    if state_changed:
                        changed_hospital_ids.add(hospital_id)
            first_dashboard_started = time.perf_counter()
            refresh_current_dashboard()
            self._write_import_report(report, target_dir)
            stage_durations["first_dashboard"] = round(time.perf_counter() - first_dashboard_started, 4)
            if on_dashboard_ready is not None:
                try:
                    on_dashboard_ready(target_dir / "dashboard" / "index.html")
                except Exception:
                    logger.warning("대시보드 준비 콜백을 실행하지 못했습니다.", exc_info=True)
            if mock_mode or provider_id == "mock":
                provider = self.provider_registry.create("mock")
            elif provider_id == "local-cli":
                provider = self.provider_registry.create(provider_id, cli=model_id)
            else:
                api_key = self.credential_store.get(provider_id)
                provider = self.provider_registry.create(provider_id, api_key=api_key or "", model=model_id)

            document_result = convert_source_documents(
                source_dir, target_dir, extensions, provider,
                on_progress=lambda current, total, name: report_progress("files", current, total, f"원본 파일 읽기·문서 변환 · {current}/{total} · {name}"),
                cancel_event=cancel_event,
            )
            cancelled_stage = "files" if document_result.cancelled else None
            report.source_dir = str(source_dir)
            report.source_files = document_result.source_files
            report.files_seen = document_result.files_seen
            report.documents_converted_count = document_result.files_converted
            structured_failures = {
                issue.file_name
                for issue in report.issues
                if issue.code in {
                    "invalid_workbook",
                    "invalid_csv",
                    "missing_header",
                    "missing_required_columns",
                }
            }
            document_issues = [
                issue
                for issue in document_result.issues
                if issue.file_name not in structured_failures
            ]
            report.files_failed += len({issue.file_name for issue in document_issues})
            report.issues.extend(document_issues)
            channels_collected = posts_collected = channels_needing_review = channel_failures = channel_discarded = 0
            public_materials_collected = public_materials_discarded = 0
            video_analyses_completed = video_analyses_partial = video_analysis_failures = 0
            failure_details: list[dict[str, str]] = []
            skipped_reason = ""
            collection_cancelled = False
            collection_started = time.perf_counter()
            if settings.auto_collect_hospital_channels:
                discover = getattr(provider, "collect_public_materials", None)
                if not callable(discover):
                    discover = getattr(provider, "discover_channels_and_posts", None)
                supported = callable(discover) and (
                    mock_mode or provider_id == "mock" or
                    (provider_id == "local-cli" and model_id == "claude")
                )
                if not supported:
                    skipped_reason = "자동 수집은 local-cli claude에서만 지원됩니다."
                else:
                    target_hospitals = [
                        hospital
                        for hospital_id in dict.fromkeys(report.source_hospital_ids)
                        if (hospital := repository.get_hospital(hospital_id)) is not None
                    ]
                    service = ChannelDiscoveryService(repository)
                    started_hospital_ids: set[str] = set()
                    for index, hospital in enumerate(target_hospitals, 1):
                        if hospital.hospital_id in started_hospital_ids:
                            continue
                        state, state_changed = repository.ensure_hospital_investigation(hospital.hospital_id)
                        if state_changed:
                            changed_hospital_ids.add(hospital.hospital_id)
                        if state.status == INVESTIGATION_COMPLETED:
                            continue
                        if cancel_event is not None and cancel_event.is_set():
                            collection_cancelled = True
                            cancelled_stage = cancelled_stage or "channels"
                            break
                        started_hospital_ids.add(hospital.hospital_id)
                        report_progress(
                            "channels",
                            index,
                            len(target_hospitals),
                            f"병원별 공개 자료 수집 · {index}/{len(target_hospitals)} · {hospital.hospital_name}",
                        )
                        repository.begin_hospital_investigation(hospital.hospital_id)
                        changed_hospital_ids.add(hospital.hospital_id)
                        dashboard_dirty = True
                        refresh_current_dashboard()
                        try:
                            raw_response = discover(hospital)
                            discovery_parsed = False
                            try:
                                channels, posts, discarded = parse_discovery_response(raw_response)
                                discovery_parsed = True
                            except ProviderRequestError:
                                # A provider may return valid public materials while its legacy
                                # channel/post envelope is incomplete; keep the material portion.
                                channels, posts, discarded = [], [], 1
                            channel_discarded += discarded
                            checked_at = datetime.now(timezone.utc)
                            materials_parsed = False
                            try:
                                public_materials, restrictions, material_discarded = parse_public_material_response(
                                    raw_response,
                                    hospital.hospital_id,
                                    checked_at=checked_at,
                                )
                                materials_parsed = True
                            except ProviderRequestError:
                                # Legacy channel-only providers still yield their posts below.
                                public_materials, restrictions, material_discarded = [], (), 1
                            if not discovery_parsed and not materials_parsed:
                                raise ProviderRequestError("공개 자료 수집 응답을 해석하지 못했습니다.")
                            public_materials_discarded += material_discarded
                            for restriction in restrictions:
                                repository.save_public_collection_status(
                                    hospital.hospital_id,
                                    restriction.platform,
                                    COLLECTION_ACCESS_RESTRICTED,
                                    restriction.reason,
                                    checked_at,
                                )
                            for candidate in channels:
                                if candidate.confidence >= 0.7:
                                    repository.add_auto_channel(Channel(hospital.hospital_id, candidate.platform,
                                                                        candidate.channel_name, candidate.url))
                                    channels_collected += 1
                                else:
                                    service.save_candidates(hospital.hospital_id, [candidate])
                                    channels_needing_review += 1
                            for post in posts:
                                repository.add_content(ContentItem(hospital.hospital_id, post.platform, post.title,
                                    post.url, post.summary, post.published_at, None, "pending", None))
                                posts_collected += 1
                            analyzer = getattr(provider, "analyze_video", None)
                            for material in public_materials:
                                repository.save_public_material(material)
                                repository.save_public_collection_status(
                                    hospital.hospital_id,
                                    material.platform,
                                    material.collection_status,
                                    material.analysis_error if material.collection_status == COLLECTION_FAILED else "",
                                    material.checked_at,
                                )
                                public_materials_collected += 1
                                if not material.is_video or material.analysis_status != ANALYSIS_NOT_REQUESTED:
                                    continue
                                if not callable(analyzer):
                                    repository.save_public_material(replace(
                                        material,
                                        analysis_status=ANALYSIS_METADATA_ONLY,
                                        analysis_scope=ANALYSIS_SCOPE_METADATA,
                                        analysis_error="영상 분석을 지원하는 AI 제공자가 선택되지 않았습니다.",
                                    ))
                                    video_analyses_partial += 1
                                    continue
                                try:
                                    analysis = parse_video_analysis_response(analyzer(material), material.url)
                                    repository.save_public_material(apply_video_analysis(material, analysis))
                                    if analysis.analysis_status == ANALYSIS_COMPLETED:
                                        video_analyses_completed += 1
                                    elif analysis.analysis_status in {
                                        ANALYSIS_METADATA_ONLY,
                                        ANALYSIS_PARTIAL,
                                        ANALYSIS_ACCESS_RESTRICTED,
                                    }:
                                        video_analyses_partial += 1
                                    else:
                                        video_analysis_failures += 1
                                except (ProviderRequestError, TimeoutError, OSError, ValueError) as exc:
                                    repository.save_public_material(replace(
                                        material,
                                        analysis_status=ANALYSIS_FAILED,
                                        analysis_scope=ANALYSIS_SCOPE_METADATA,
                                        analysis_error=str(exc)[:300] or "영상 분석에 실패했습니다.",
                                    ))
                                    video_analysis_failures += 1
                            repository.clear_public_collection_failure(hospital.hospital_id)
                            repository.complete_hospital_investigation(hospital.hospital_id)
                            changed_hospital_ids.add(hospital.hospital_id)
                            dashboard_dirty = True
                        except (ProviderRequestError, TimeoutError, OSError, ValueError, RuntimeError) as exc:
                            if cancel_event is not None and cancel_event.is_set():
                                collection_cancelled = True
                                cancelled_stage = cancelled_stage or "channels"
                                repository.cancel_hospital_investigation(hospital.hospital_id)
                            else:
                                channel_failures += 1
                                failure_details.append({"hospital_id": hospital.hospital_id,
                                                        "reason": type(exc).__name__})
                                reason = sanitize_provider_error_message(str(exc))[:300]
                                repository.save_public_collection_status(
                                    hospital.hospital_id,
                                    "공개 자료",
                                    COLLECTION_FAILED,
                                    reason,
                                    datetime.now(timezone.utc),
                                )
                                repository.fail_hospital_investigation(hospital.hospital_id, reason)
                            changed_hospital_ids.add(hospital.hospital_id)
                            dashboard_dirty = True
                        finally:
                            refresh_current_dashboard()
            stage_durations["ai_collection"] = round(time.perf_counter() - collection_started, 4)

            classified_count = 0
            needs_review_count = sum(
                1
                for hospital in repository.list_hospitals()
                for content in repository.list_contents(hospital.hospital_id)
                if content.relevance_status == "needs_review"
            )
            if cancel_event is not None and cancel_event.is_set():
                cancelled_stage = cancelled_stage or "classification"
            else:
                # Public hospital research keeps every imported content item. Product
                # keyword registration and AI classification are intentionally no longer
                # part of the default workflow.
                report_progress("classification", 1, 1, "콘텐츠 현황을 제품명 없이 보존합니다.")

            for script in repository.list_scripts():
                if cancel_event is not None and cancel_event.is_set():
                    cancelled_stage = cancelled_stage or "summaries"
                    break
                if script.script_text and not script.summary:
                    summary = provider.summarize_script(script.script_text)
                    repository.upsert_script(replace(script, summary=summary))
                    dashboard_dirty = True
                    for hospital in repository.list_hospitals():
                        if any(item.url == script.content_url for item in repository.list_contents(hospital.hospital_id)):
                            changed_hospital_ids.add(hospital.hospital_id)
                            break

            output_hospitals = repository.list_hospitals()
            mock_provider = MockProvider()

            class CancellationAwareProvider:
                def __getattr__(self, name):
                    method = getattr(provider, name)
                    if not callable(method):
                        return method

                    def call(*args, **kwargs):
                        nonlocal cancelled_stage
                        if cancel_event is not None and cancel_event.is_set():
                            cancelled_stage = cancelled_stage or "outputs"
                            fallback = getattr(mock_provider, name, None)
                            if callable(fallback):
                                return fallback(*args, **kwargs)
                        return method(*args, **kwargs)

                    return call

            for hospital in output_hospitals:
                if not (target_dir / "wiki" / f"{hospital.hospital_id}.md").is_file():
                    changed_hospital_ids.add(hospital.hospital_id)
            changed_hospital_ids.update(missing_script_hospital_ids(repository, target_dir))
            dashboard_path = target_dir / "dashboard" / "index.html"
            dashboard_data_path = target_dir / "dashboard" / "data.js"
            excel_path = target_dir / "exports" / "marketing.xlsx"
            needs_scripts_index = bool(repository.list_scripts()) and not (target_dir / "scripts" / "index.json").is_file()
            refresh_shared = (
                bool(changed_hospital_ids)
                or not dashboard_path.is_file()
                or not dashboard_data_path.is_file()
                or not excel_path.is_file()
            )
            output_started = time.perf_counter()
            if changed_hospital_ids or refresh_shared or needs_scripts_index:
                outputs = generate_outputs(
                    repository,
                    target_dir,
                    CancellationAwareProvider(),
                    import_report=report,
                    on_progress=lambda current, total, name: report_progress("outputs", current, total, f"변경된 위키·대시보드·엑셀 생성 · {current}/{total} · {name}"),
                    should_persist_summaries=lambda: cancel_event is None or not cancel_event.is_set(),
                    reuse_summaries=True,
                    hospital_ids=sorted(changed_hospital_ids),
                    refresh_shared=refresh_shared,
                    refresh_summary_ids=report.hospital_fields_changed_ids,
                )
                if refresh_shared:
                    dashboard_dirty = False
            else:
                outputs = OutputManifest([], dashboard_path, excel_path)
            stage_durations["output_refresh"] = round(time.perf_counter() - output_started, 4)
            report_progress(
                "outputs",
                max(len(output_hospitals), 1),
                max(len(output_hospitals), 1),
                "변경된 산출물 생성 완료" if changed_hospital_ids or refresh_shared or needs_scripts_index else "변경된 산출물이 없어 기존 파일을 유지합니다.",
            )
            result = WorkflowResult(
                report=report,
                outputs=outputs,
                classified_count=classified_count,
                needs_review_count=needs_review_count,
                channels_collected=channels_collected,
                posts_collected=posts_collected,
                channels_needing_review=channels_needing_review,
                channel_failures=channel_failures,
                channel_discarded=channel_discarded,
                channel_failure_details=tuple(failure_details),
                channel_collection_skipped_reason=skipped_reason,
                channel_collection_cancelled=collection_cancelled,
                cancelled_stage=cancelled_stage,
                public_materials_collected=public_materials_collected,
                public_materials_discarded=public_materials_discarded,
                video_analyses_completed=video_analyses_completed,
                video_analyses_partial=video_analyses_partial,
                video_analysis_failures=video_analysis_failures,
                stage_durations=stage_durations,
            )
            logger.info("일괄 조사 단계 소요 시간(초): %s", stage_durations)
            self._write_import_report(report, target_dir, result)
            return result
        finally:
            if dashboard_dirty:
                refresh_current_dashboard()
            repository.close()

    @staticmethod
    def _write_import_report(report: ImportReport, target_dir: Path, result: WorkflowResult | None = None) -> Path:
        path = target_dir / "reports" / "last-import.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "source_dir": report.source_dir,
            "source_files": report.source_files,
            "files_seen": report.files_seen,
            "files_failed": report.files_failed,
            "documents_converted_count": report.documents_converted_count,
            "inserted_count": report.inserted_count,
            "updated_count": report.updated_count,
            "unchanged_count": report.unchanged_count,
            "inserted_hospital_ids": report.inserted_hospital_ids,
            "updated_hospital_ids": report.updated_hospital_ids,
            "changed_hospital_ids": report.changed_hospital_ids,
            "hospital_fields_changed_ids": report.hospital_fields_changed_ids,
            "source_hospital_ids": report.source_hospital_ids,
            "missing_hospital_ids": report.missing_hospital_ids,
            "issues": [asdict(issue) for issue in report.issues],
            "stage_durations": result.stage_durations if result else {},
            "timings": result.stage_durations if result else {},
            "channel_collection": ({
                "channels_collected": result.channels_collected,
                "posts_collected": result.posts_collected,
                "channels_needing_review": result.channels_needing_review,
                "channel_failures": result.channel_failures,
                "channel_failure_details": list(result.channel_failure_details),
                "channel_discarded": result.channel_discarded,
                "skipped_reason": result.channel_collection_skipped_reason,
                "cancelled": result.channel_collection_cancelled,
                "cancelled_stage": result.cancelled_stage,
                "public_materials_collected": result.public_materials_collected,
                "public_materials_discarded": result.public_materials_discarded,
                "video_analyses_completed": result.video_analyses_completed,
                "video_analyses_partial": result.video_analyses_partial,
                "video_analysis_failures": result.video_analysis_failures,
            } if result else {}),
            "public_material_collection": ({
                "materials_collected": result.public_materials_collected,
                "materials_discarded": result.public_materials_discarded,
                "video_analyses_completed": result.video_analyses_completed,
                "video_analyses_partial": result.video_analyses_partial,
                "video_analysis_failures": result.video_analysis_failures,
            } if result else {}),
        }
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
        return path
