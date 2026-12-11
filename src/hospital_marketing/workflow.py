from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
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
from .providers import ProviderRequestError
from .importer import ImportService
from .outputs.dashboard import refresh_dashboard
from .outputs.generate import OutputManifest, generate_outputs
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
from .repository import Repository
from .settings import SettingsStore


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
        cancel_event=None,
    ) -> WorkflowResult:
        source_dir = Path(source_dir)
        target_dir = Path(target_dir)
        settings = self.settings_store.load()
        products = tuple(sorted(
            (keyword.term for keyword in settings.product_keywords if keyword.enabled),
            key=len,
            reverse=True,
        ))
        last_percent = 0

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

        def refresh_current_dashboard() -> None:
            try:
                refresh_dashboard(
                    repository,
                    target_dir,
                    registered_products=products,
                    import_report=report,
                )
            except OSError:
                if on_progress:
                    on_progress(WorkflowProgress("outputs", 0, 1, "대시보드 갱신에 실패했습니다.", last_percent))

        try:
            existing_ids = {hospital.hospital_id for hospital in repository.list_hospitals()}
            report = ImportService(repository).import_folder(
                source_dir,
                enabled_extensions=extensions,
                exclude_dir=target_dir,
                on_progress=lambda current, total, name: report_progress("files", current, total, f"원본 파일 읽기·문서 변환 · {current}/{total} · {name}"),
            )
            report.issues.extend(large_source_file_issue(item) for item in large_source_files)
            refresh_current_dashboard()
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
            if settings.auto_collect_hospital_channels:
                discover = getattr(provider, "collect_public_materials", None)
                if not callable(discover):
                    discover = getattr(provider, "discover_channels_and_posts", None)
                supported = callable(discover) and (mock_mode or provider_id == "mock" or
                             (provider_id == "local-cli" and model_id == "claude"))
                if not supported:
                    skipped_reason = "자동 수집은 목업 또는 local-cli claude에서만 지원됩니다."
                else:
                    new_hospitals = [hospital for hospital in repository.list_hospitals()
                                     if hospital.hospital_id not in existing_ids]
                    service = ChannelDiscoveryService(repository)
                    for index, hospital in enumerate(new_hospitals, 1):
                        if cancel_event is not None and cancel_event.is_set():
                            collection_cancelled = True
                            cancelled_stage = cancelled_stage or "channels"
                            break
                        report_progress("channels", index, len(new_hospitals), f"신규 병원 채널·게시물 수집 · {index}/{len(new_hospitals)} · {hospital.hospital_name}")
                        try:
                            raw_response = discover(hospital)
                            try:
                                channels, posts, discarded = parse_discovery_response(raw_response)
                            except ProviderRequestError:
                                # A provider may return valid public materials while its legacy
                                # channel/post envelope is incomplete; keep the material portion.
                                channels, posts, discarded = [], [], 1
                            channel_discarded += discarded
                            checked_at = datetime.now(timezone.utc)
                            try:
                                public_materials, restrictions, material_discarded = parse_public_material_response(
                                    raw_response,
                                    hospital.hospital_id,
                                    checked_at=checked_at,
                                )
                            except ProviderRequestError:
                                # Legacy channel-only providers still yield their posts below.
                                public_materials, restrictions, material_discarded = [], (), 1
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
                        except (ProviderRequestError, TimeoutError, OSError) as exc:
                            channel_failures += 1
                            failure_details.append({"hospital_id": hospital.hospital_id,
                                                    "reason": type(exc).__name__})
                            repository.save_public_collection_status(
                                hospital.hospital_id,
                                "공개 자료",
                                COLLECTION_FAILED,
                                str(exc)[:300],
                                datetime.now(timezone.utc),
                            )
                refresh_current_dashboard()

            classified_count = 0
            needs_review_count = 0
            hospitals = repository.list_hospitals()
            for hospital_index, hospital in enumerate(hospitals, 1):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled_stage = cancelled_stage or "classification"
                    break
                contents_to_classify = []
                for content in repository.list_contents(hospital.hospital_id):
                    if content.relevance_status != "pending":
                        if content.relevance_status == "needs_review":
                            needs_review_count += 1
                        continue
                    contents_to_classify.append(content)
                if contents_to_classify:
                    report_progress("classification", hospital_index, len(hospitals), f"AI 콘텐츠 분류 · 병원 {hospital_index}/{len(hospitals)} · {hospital.hospital_name}")
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled_stage = cancelled_stage or "classification"
                        break
                    batch_method = getattr(provider, "classify_contents", None)
                    results = (batch_method(contents_to_classify, products) if provider_id == "local-cli" and not mock_mode and batch_method
                               else [provider.classify_content(content, products) for content in contents_to_classify])
                    for content, result in zip(contents_to_classify, results):
                        repository.add_content(replace(content, relevance_status=result.relevance_status,
                                                       matched_product=result.matched_product, evidence=result.evidence))
                        classified_count += 1
                        if result.relevance_status == "needs_review":
                            needs_review_count += 1
            refresh_current_dashboard()

            for script in repository.list_scripts():
                if cancel_event is not None and cancel_event.is_set():
                    cancelled_stage = cancelled_stage or "summaries"
                    break
                if script.script_text and not script.summary:
                    repository.upsert_script(replace(script, summary=provider.summarize_script(script.script_text)))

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

            outputs = generate_outputs(
                repository,
                target_dir,
                CancellationAwareProvider(),
                registered_products=products,
                import_report=report,
                on_progress=lambda current, total, name: report_progress("outputs", current, total, f"위키·대시보드·엑셀 생성 · {current}/{total} · {name}"),
                should_persist_summaries=lambda: cancel_event is None or not cancel_event.is_set(),
            )
            report_progress("outputs", max(len(output_hospitals), 1), max(len(output_hospitals), 1), "위키·대시보드·엑셀 생성 완료")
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
            )
            self._write_import_report(report, target_dir, result)
            return result
        finally:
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
            "missing_hospital_ids": report.missing_hospital_ids,
            "issues": [asdict(issue) for issue in report.issues],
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
