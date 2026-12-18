import json
import time

import pytest

from hospital_marketing.settings import AppSettings, SettingsStore
from hospital_marketing.workflow import ImportWorkflow
from scripts.create_mock_workbooks import build_fixtures


def test_workflow_initial_and_weekly_runs_persist_and_regenerate_outputs(tmp_path):
    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    target = tmp_path / "target"
    settings = SettingsStore(tmp_path / "settings.json")
    settings.save(AppSettings(source_dir=fixtures / "initial", target_dir=target, mock_mode=True,
                             auto_collect_hospital_channels=False))
    workflow = ImportWorkflow(settings_store=settings)

    first = workflow.run(fixtures / "initial", target)
    second = workflow.run(fixtures / "weekly", target)

    assert (first.report.inserted_count, first.classified_count) == (3, 0)
    assert (second.report.inserted_count, second.report.updated_count, second.report.unchanged_count) == (1, 1, 1)
    assert second.report.missing_hospital_ids == ["MOCK-003"]
    assert second.outputs.dashboard.is_file()
    assert second.outputs.excel.is_file()
    assert len(list((target / "wiki").glob("*.md"))) == 4
    html = second.outputs.dashboard.read_text(encoding="utf-8")
    assert "울트라클리어" in (target / "dashboard" / "data.js").read_text(encoding="utf-8")
    assert "병원 일상 브이로그" in (target / "dashboard" / "data.js").read_text(encoding="utf-8")
    report = json.loads((target / "reports" / "last-import.json").read_text(encoding="utf-8"))
    assert report["inserted_count"] == 1
    assert "api_key" not in json.dumps(report)


def test_dashboard_is_refreshed_without_product_classification(tmp_path):
    from hospital_marketing.ai.mock import MockProvider
    from hospital_marketing.ai.registry import ProviderRegistry

    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)

    class FailingProvider(MockProvider):
        def classify_content(self, *_args, **_kwargs):
            raise RuntimeError("mock classification failure")

    workflow = ImportWorkflow(
        settings_store=SettingsStore(tmp_path / "settings.json"),
        provider_registry=ProviderRegistry({"mock": lambda **_: FailingProvider()}),
    )
    target = tmp_path / "target"

    result = workflow.run(fixtures / "initial", target, mock_mode=True)

    dashboard = (target / "dashboard" / "index.html").read_text(encoding="utf-8")
    assert "MOCK-001" in (target / "dashboard" / "data.js").read_text(encoding="utf-8")
    assert result.classified_count == 0


def test_mock_workflow_collects_channels_and_recent_posts_only_for_new_hospitals(tmp_path):
    from hospital_marketing.repository import Repository

    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    target = tmp_path / "target"
    workflow = ImportWorkflow(settings_store=SettingsStore(tmp_path / "settings.json"))

    first = workflow.run(fixtures / "initial", target, mock_mode=True)
    second = workflow.run(fixtures / "weekly", target, mock_mode=True)

    assert (first.channels_collected, first.posts_collected) == (3, 3)
    assert (second.channels_collected, second.posts_collected) == (1, 1)
    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    assert len(repository.list_channels("MOCK-001")) == 2
    assert len(repository.list_contents("MOCK-001")) == 3
    source = repository.connection.execute(
        "SELECT source FROM channels WHERE hospital_id='MOCK-001' AND url='https://instagram.com/mock-hospital'"
    ).fetchone()[0]
    repository.close()
    assert source == "자동 수집"
    report = json.loads((target / "reports" / "last-import.json").read_text(encoding="utf-8"))
    assert report["channel_collection"]["channels_collected"] == 1
    assert "목업 병원 소식" in (target / "dashboard" / "data.js").read_text(encoding="utf-8")
    assert "목업 병원 소식" in (target / "wiki" / "MOCK-001.md").read_text(encoding="utf-8")


def test_workflow_cancel_event_stops_before_next_hospital(tmp_path):
    from threading import Event
    from hospital_marketing.ai.registry import ProviderRegistry
    from hospital_marketing.ai.mock import MockProvider

    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    cancel = Event()
    calls = []
    class CancellingProvider(MockProvider):
        def discover_channels_and_posts(self, hospital):
            calls.append(hospital.hospital_id)
            return super().discover_channels_and_posts(hospital)
    registry = ProviderRegistry({"mock": lambda **_: CancellingProvider()})
    result = ImportWorkflow(settings_store=SettingsStore(tmp_path / "settings.json"), provider_registry=registry).run(
        fixtures / "initial", tmp_path / "target", mock_mode=True, cancel_event=cancel,
        on_progress=lambda progress: cancel.set() if progress.stage == "channels" else None)
    assert len(calls) == 1
    assert result.channel_collection_cancelled


def test_workflow_preserves_content_without_product_classification(tmp_path):
    from hospital_marketing.domain import ContentItem, Hospital
    from hospital_marketing.repository import Repository

    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    repository.upsert_hospital(Hospital("MOCK-001", "목업 병원"))
    repository.add_content(ContentItem("MOCK-001", "YouTube", "제목", "https://example.test", "", None, None, "pending", None))
    repository.close()

    class Provider:
        classify_calls = 0
        def classify_content(self, *_args):
            self.classify_calls += 1
            raise AssertionError("제품 분류를 호출하면 안 됩니다.")
        def summarize_hospital(self, *_args): return "요약"
        def convert_document_to_markdown(self, _name, text): return text

    provider = Provider()
    class Registry:
        def create(self, *_args, **_kwargs): return provider

    result = ImportWorkflow(settings_store=SettingsStore(tmp_path / "settings.json"), provider_registry=Registry()).run(
        source, target,
    )

    assert result.cancelled_stage is None
    assert provider.classify_calls == 0
    assert result.outputs.dashboard.is_file()
    assert result.outputs.excel.is_file()
    assert (target / "wiki" / "MOCK-001.md").is_file()
    saved = Repository(target / "data" / "app.db")
    saved.initialize()
    assert saved.list_contents("MOCK-001")[0].relevance_status == "pending"
    saved.close()


@pytest.mark.parametrize("cancel_stage", ["files", "outputs"])
def test_workflow_cancel_stops_remaining_ai_calls(tmp_path, cancel_stage):
    from threading import Event
    from hospital_marketing.ai.base import RelevanceResult
    from hospital_marketing.domain import Hospital
    from hospital_marketing.repository import Repository

    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    (source / "notes.txt").write_text("목업 원본", encoding="utf-8")
    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    repository.upsert_hospital(Hospital("MOCK-001", "목업 병원"))
    repository.close()

    class Provider:
        conversion_calls = 0
        hospital_summary_calls = 0
        def convert_document_to_markdown(self, _name, text):
            self.conversion_calls += 1
            return text
        def classify_content(self, *_args): return RelevanceResult("relevant", "제품", "근거")
        def summarize_script(self, *_args): return "요약"
        def summarize_hospital(self, hospital):
            self.hospital_summary_calls += 1
            return hospital.hospital_name

    provider = Provider()
    class Registry:
        def create(self, *_args, **_kwargs): return provider

    cancel = Event()
    result = ImportWorkflow(settings_store=SettingsStore(tmp_path / "settings.json"), provider_registry=Registry()).run(
        source, target, cancel_event=cancel,
        on_progress=lambda progress: cancel.set() if progress.stage == cancel_stage else None,
    )

    assert result.cancelled_stage == cancel_stage
    assert result.outputs.dashboard.is_file()
    if cancel_stage == "files":
        assert provider.conversion_calls == 0
    else:
        assert provider.hospital_summary_calls == 0


def test_workflow_cancellation_during_channels_stops_collection_and_classification(tmp_path):
    from threading import Event
    from hospital_marketing.ai.mock import MockProvider
    from hospital_marketing.ai.registry import ProviderRegistry

    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    target = tmp_path / "target"
    cancel = Event()
    calls = []

    class CancellingProvider(MockProvider):
        def discover_channels_and_posts(self, hospital):
            calls.append(hospital.hospital_id)
            return super().discover_channels_and_posts(hospital)

        def classify_content(self, item, products=()):
            pytest.fail("취소 뒤에는 AI 분류를 호출하지 않습니다.")

    registry = ProviderRegistry({"mock": lambda **_: CancellingProvider()})
    result = ImportWorkflow(
        settings_store=SettingsStore(tmp_path / "settings.json"), provider_registry=registry
    ).run(
        fixtures / "initial", target, mock_mode=True, cancel_event=cancel,
        on_progress=lambda item: cancel.set() if item.stage == "channels" else None,
    )

    assert len(calls) == 1
    assert result.cancelled_stage == "channels"
    assert result.outputs.dashboard.is_file()


def test_workflow_cancellation_during_summaries_stops_after_first_script(tmp_path):
    from threading import Event
    from hospital_marketing.domain import ContentScript
    from hospital_marketing.repository import Repository

    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    repository.upsert_script(ContentScript("https://example.test/1", "본문 1", "", "미활용", None))
    repository.upsert_script(ContentScript("https://example.test/2", "본문 2", "", "미활용", None))
    repository.close()
    cancel = Event()

    class Provider:
        summarize_calls = 0

        def summarize_script(self, _text):
            self.summarize_calls += 1
            cancel.set()
            return "목업 요약"

        def summarize_hospital(self, hospital):
            return hospital.hospital_name

        def convert_document_to_markdown(self, _name, text):
            return text

    provider = Provider()

    class Registry:
        def create(self, *_args, **_kwargs):
            return provider

    result = ImportWorkflow(
        settings_store=SettingsStore(tmp_path / "settings.json"), provider_registry=Registry()
    ).run(source, target, cancel_event=cancel)

    assert provider.summarize_calls == 1
    assert result.cancelled_stage == "summaries"
    assert result.outputs.dashboard.is_file()


def test_dashboard_includes_current_app_generator_metadata(tmp_path):
    from hospital_marketing.version import APP_VERSION
    from hospital_marketing.repository import Repository

    target = tmp_path / "target"
    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    result = ImportWorkflow(settings_store=SettingsStore(tmp_path / "settings.json")).run(tmp_path / "source", target)
    repository.close()
    html = result.outputs.dashboard.read_text(encoding="utf-8")
    assert f'<meta name="generator" content="hospital-marketing {APP_VERSION}">' in html


def test_channel_discovery_failure_is_recorded_and_other_hospitals_continue(tmp_path):
    from hospital_marketing.ai.registry import ProviderRegistry
    from hospital_marketing.ai.mock import MockProvider
    from hospital_marketing.providers import ProviderRequestError

    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    class FailingProvider(MockProvider):
        def discover_channels_and_posts(self, hospital):
            if hospital.hospital_id == "MOCK-001":
                raise ProviderRequestError("provider unavailable")
            return super().discover_channels_and_posts(hospital)
    target = tmp_path / "target"
    result = ImportWorkflow(settings_store=SettingsStore(tmp_path / "settings.json"),
                            provider_registry=ProviderRegistry({"mock": lambda **_: FailingProvider()})).run(
        fixtures / "initial", target, mock_mode=True)
    report = json.loads((target / "reports" / "last-import.json").read_text(encoding="utf-8"))
    assert result.channel_failures == 1
    assert report["channel_collection"]["channel_failure_details"] == [
        {"hospital_id": "MOCK-001", "reason": "ProviderRequestError"}]
    assert result.channels_collected > 0


def test_low_confidence_channel_is_pending_and_visible_in_wiki_and_dashboard(tmp_path):
    from hospital_marketing.ai.mock import MockProvider
    from hospital_marketing.ai.registry import ProviderRegistry

    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    class LowConfidenceProvider(MockProvider):
        def discover_channels_and_posts(self, hospital):
            return '{"channels":[{"platform":"인스타그램","channel_name":"확인 계정","url":"https://instagram.com/mock-pending","evidence":"목업 근거","confidence":0.6}],"posts":[]}'
    target = tmp_path / "target"
    result = ImportWorkflow(settings_store=SettingsStore(tmp_path / "settings.json"),
                            provider_registry=ProviderRegistry({"mock": lambda **_: LowConfidenceProvider()})).run(
        fixtures / "initial", target, mock_mode=True)
    assert result.channels_needing_review == 3
    dashboard = (target / "dashboard" / "index.html").read_text(encoding="utf-8")
    assert "확인 계정" in (target / "dashboard" / "data.js").read_text(encoding="utf-8")
    assert "channel_candidates.map" in dashboard
    wiki = (target / "wiki" / "MOCK-001.md").read_text(encoding="utf-8")
    assert "### 확인 필요" in wiki
    assert "확인 계정" in wiki


def test_non_claude_local_cli_reports_auto_collection_skip(tmp_path):
    from hospital_marketing.ai.mock import MockProvider
    from hospital_marketing.ai.registry import ProviderRegistry
    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    result = ImportWorkflow(settings_store=SettingsStore(tmp_path / "settings.json"),
                            provider_registry=ProviderRegistry({"local-cli": lambda **_: MockProvider()})).run(
        fixtures / "initial", tmp_path / "target", provider_id="local-cli", model_id="codex", mock_mode=False)
    assert result.channel_failures == 0
    assert "local-cli claude" in result.channel_collection_skipped_reason
    report = json.loads((tmp_path / "target" / "reports" / "last-import.json").read_text(encoding="utf-8"))
    assert report["channel_collection"]["skipped_reason"]


def test_workflow_converts_enabled_documents_to_wiki_markdown(tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    (source / "weekly-note.txt").write_text("목업 병원 정보", encoding="utf-8")
    (source / "disabled.csv").write_text("hospital_id,hospital_name\\nMOCK-X,제외", encoding="utf-8")
    settings = SettingsStore(tmp_path / "settings.json")
    workflow = ImportWorkflow(settings_store=settings)

    result = workflow.run(source, target, enabled_extensions=(".txt",))

    markdown = target / "wiki" / "source-documents" / "weekly-note_txt.md"
    assert markdown.is_file()
    assert "목업 병원 정보" in markdown.read_text(encoding="utf-8")
    assert not (target / "wiki" / "source-documents" / "disabled_csv.md").exists()
    assert result.report.documents_converted_count == 1
    assert result.report.files_seen == 1
    report = json.loads((target / "reports" / "last-import.json").read_text(encoding="utf-8"))
    assert report["documents_converted_count"] == 1
    assert report["source_dir"] == str(source)
    assert report["source_files"] == ["weekly-note.txt"]


def test_corrupt_selected_workbook_is_counted_as_one_failed_file(tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    (source / "broken.xlsx").write_bytes(b"not an xlsx archive")
    workflow = ImportWorkflow(settings_store=SettingsStore(tmp_path / "settings.json"))

    result = workflow.run(source, target, enabled_extensions=(".xlsx",))

    assert result.report.files_seen == 1
    assert result.report.files_failed == 1
    assert len(result.report.issues) == 1
    assert result.report.issues[0].code == "invalid_workbook"


def test_workflow_ignores_legacy_product_keywords(tmp_path):
    from hospital_marketing.domain import ContentItem, Hospital
    from hospital_marketing.settings import ProductKeyword

    class CapturingProvider:
        def __init__(self):
            self.products = None

        def classify_content(self, item, products):
            self.products = tuple(products)
            from hospital_marketing.ai.base import RelevanceResult
            return RelevanceResult("relevant", "울트라클리어 엘리트", "목업 근거")

        def summarize_hospital(self, hospital):
            return "요약"

        def convert_document_to_markdown(self, source_name, extracted_text):
            return extracted_text

    provider = CapturingProvider()
    class Registry:
        def create(self, *_args, **_kwargs):
            return provider

    settings = SettingsStore(tmp_path / "settings.json")
    settings.save(AppSettings(product_keywords=(
        ProductKeyword("울트라클리어", True),
        ProductKeyword("울트라클리어 엘리트", True),
        ProductKeyword("리뉴비온", False),
    )))
    source = tmp_path / "source"
    source.mkdir()
    target = tmp_path / "target"
    from hospital_marketing.repository import Repository
    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    repository.upsert_hospital(Hospital("MOCK-001", "목업 병원"))
    repository.add_content(ContentItem("MOCK-001", "YouTube", "울트라클리어 엘리트 시술 후기", "https://example.test", "", None, None, "pending", None))
    repository.close()

    ImportWorkflow(settings_store=settings, provider_registry=Registry()).run(source, target)

    assert provider.products is None
    saved = Repository(target / "data" / "app.db")
    saved.initialize()
    assert saved.list_contents("MOCK-001")[0].relevance_status == "pending"
    saved.close()


@pytest.mark.parametrize("provider_id,mock_mode,use_batch", [
    ("local-cli", False, True),
    ("openai", False, False),
    ("local-cli", True, False),
])
def test_workflow_does_not_call_legacy_classification_methods_and_reports_progress(tmp_path, provider_id, mock_mode, use_batch):
    from hospital_marketing.ai.base import RelevanceResult
    from hospital_marketing.domain import ContentItem, Hospital
    from hospital_marketing.repository import Repository

    class FakeProvider:
        def __init__(self):
            self.single_calls = []
            self.batch_calls = []

        def classify_content(self, item, products):
            self.single_calls.append(item)
            return RelevanceResult("relevant", "제품", "단건 근거")

        def classify_contents(self, items, products):
            self.batch_calls.append(tuple(items))
            return [RelevanceResult("relevant", "제품", "일괄 근거") for _item in items]

        def summarize_script(self, text):
            return "요약"

        def summarize_hospital(self, hospital):
            return "요약"

        def convert_document_to_markdown(self, source_name, text):
            return text

    provider = FakeProvider()

    class Registry:
        def create(self, *_args, **_kwargs):
            return provider

    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    repository = Repository(target / "data" / "app.db")
    repository.initialize()
    repository.upsert_hospital(Hospital("MOCK-001", "목업 병원"))
    item = ContentItem("MOCK-001", "YouTube", "제목", "https://example.test", "", None, None, "pending", None)
    repository.add_content(item)
    repository.close()
    progress = []

    ImportWorkflow(
        settings_store=SettingsStore(tmp_path / "settings.json"), provider_registry=Registry(),
        credential_store=type("Credentials", (), {"get": lambda self, _provider_id: "test-key"})(),
    ).run(source, target, provider_id=provider_id, mock_mode=mock_mode, on_progress=progress.append)

    assert not provider.batch_calls
    assert not provider.single_calls
    classification_progress = next(item for item in progress if item.stage == "classification")
    assert classification_progress.current == 1
    assert classification_progress.total == 1
    assert classification_progress.percent >= 50
    saved = Repository(target / "data" / "app.db")
    saved.initialize()
    classified = saved.list_contents("MOCK-001")[0]
    saved.close()
    assert classified.relevance_status == "pending"
    assert classified.evidence is None


def test_workflow_progress_uses_monotonic_percentages_and_four_ordered_stages(tmp_path):
    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    settings = SettingsStore(tmp_path / "settings.json")
    settings.save(AppSettings(auto_collect_hospital_channels=True))
    progress = []

    ImportWorkflow(settings_store=settings).run(
        fixtures / "initial", tmp_path / "target", mock_mode=True,
        on_progress=progress.append,
    )

    percentages = [item.percent for item in progress]
    stages = [item.stage for item in progress]
    assert percentages[0] == 0
    assert percentages == sorted(percentages)
    assert percentages[-1] == 100
    assert stages == sorted(stages, key=("files", "channels", "classification", "outputs").index)


def test_dashboard_ready_callback_exposes_waiting_hospitals_before_collection(tmp_path):
    from hospital_marketing.ai.mock import MockProvider
    from hospital_marketing.ai.registry import ProviderRegistry

    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    target = tmp_path / "target"
    ready = []
    calls = []

    class SlowProvider(MockProvider):
        def discover_channels_and_posts(self, hospital):
            calls.append(hospital.hospital_id)
            time.sleep(0.03)
            return super().discover_channels_and_posts(hospital)

    provider = SlowProvider()
    registry = ProviderRegistry({"mock": lambda **_: provider})

    def dashboard_ready(path):
        ready.append(path)
        data = json.loads((path.parent / "data.js").read_text(encoding="utf-8").split("=", 1)[1].strip().removesuffix(";"))
        assert {item["hospital_id"] for item in data["hospitals"]} == {"MOCK-001", "MOCK-002", "MOCK-003"}
        assert {item["investigation_status"] for item in data["hospitals"]} == {"pending"}
        assert not calls

    result = ImportWorkflow(
        settings_store=SettingsStore(tmp_path / "settings.json"),
        provider_registry=registry,
    ).run(
        fixtures / "initial",
        target,
        mock_mode=True,
        on_dashboard_ready=dashboard_ready,
    )

    assert ready == [target / "dashboard" / "index.html"]
    assert len(calls) == 3
    assert result.stage_durations.keys() >= {"import_db", "first_dashboard", "ai_collection", "output_refresh"}


def test_same_source_retries_only_failed_investigations_and_preserves_results(tmp_path):
    from hospital_marketing.ai.mock import MockProvider
    from hospital_marketing.ai.registry import ProviderRegistry
    from hospital_marketing.providers import ProviderRequestError
    from hospital_marketing.repository import Repository

    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    target = tmp_path / "target"
    failing = {"MOCK-001"}
    calls = []

    class RetryProvider(MockProvider):
        def discover_channels_and_posts(self, hospital):
            calls.append(hospital.hospital_id)
            if hospital.hospital_id in failing:
                failing.remove(hospital.hospital_id)
                raise ProviderRequestError("일시적인 조사 실패")
            return super().discover_channels_and_posts(hospital)

    provider = RetryProvider()
    registry = ProviderRegistry({"mock": lambda **_: provider})
    workflow = ImportWorkflow(
        settings_store=SettingsStore(tmp_path / "settings.json"),
        provider_registry=registry,
    )

    first = workflow.run(fixtures / "initial", target, mock_mode=True)
    assert first.channel_failures == 1
    assert calls == ["MOCK-001", "MOCK-002", "MOCK-003"]

    saved = Repository(target / "data" / "app.db")
    saved.initialize()
    first_states = {item.hospital_id: item.status for item in saved.list_hospital_investigations()}
    assert first_states["MOCK-001"] == "failed"
    assert first_states["MOCK-002"] == "completed"
    assert saved.list_public_materials("MOCK-002")
    saved.close()

    second = workflow.run(fixtures / "initial", target, mock_mode=True)
    assert second.channel_failures == 0
    assert calls == ["MOCK-001", "MOCK-002", "MOCK-003", "MOCK-001"]
    saved = Repository(target / "data" / "app.db")
    saved.initialize()
    assert {item.status for item in saved.list_hospital_investigations()} == {"completed"}
    assert len(saved.list_public_materials("MOCK-002")) == 3
    saved.close()


def test_unchanged_batch_keeps_wiki_mtimes_and_missing_wiki_is_recovered(tmp_path):
    from hospital_marketing.ai.mock import MockProvider
    from hospital_marketing.ai.registry import ProviderRegistry

    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    target = tmp_path / "target"
    calls = []

    class CountingProvider(MockProvider):
        def collect_public_materials(self, hospital):
            calls.append(hospital.hospital_id)
            return super().collect_public_materials(hospital)

    provider = CountingProvider()
    workflow = ImportWorkflow(
        settings_store=SettingsStore(tmp_path / "settings.json"),
        provider_registry=ProviderRegistry({"mock": lambda **_: provider}),
    )
    workflow.run(fixtures / "initial", target, mock_mode=True)
    wiki_paths = {path.name: path.stat().st_mtime_ns for path in (target / "wiki").glob("MOCK-*.md")}
    calls.clear()
    time.sleep(0.02)

    unchanged = workflow.run(fixtures / "initial", target, mock_mode=True)

    assert calls == []
    assert unchanged.outputs.markdown_files == []
    assert {path.name: path.stat().st_mtime_ns for path in (target / "wiki").glob("MOCK-*.md")} == wiki_paths

    missing = target / "wiki" / "MOCK-002.md"
    missing.unlink()
    time.sleep(0.02)
    recovered = workflow.run(fixtures / "initial", target, mock_mode=True)
    assert recovered.outputs.markdown_files == [missing]
    assert missing.is_file()
    assert calls == []


def test_changed_hospital_refreshes_only_its_wiki_and_shared_outputs(tmp_path):
    from openpyxl import load_workbook

    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    target = tmp_path / "target"
    workflow = ImportWorkflow(settings_store=SettingsStore(tmp_path / "settings.json"))
    workflow.run(fixtures / "initial", target, mock_mode=True)
    before_wiki = {
        path.name: path.stat().st_mtime_ns
        for path in (target / "wiki").glob("MOCK-*.md")
    }
    workbook = load_workbook(fixtures / "initial" / "initial_hospitals.xlsx")
    workbook["Hospitals"]["C2"] = "변경 권역"
    workbook.save(fixtures / "initial" / "initial_hospitals.xlsx")
    time.sleep(0.02)

    result = workflow.run(fixtures / "initial", target, mock_mode=True)

    assert [path.name for path in result.outputs.markdown_files] == ["MOCK-001.md"]
    after_wiki = {
        path.name: path.stat().st_mtime_ns
        for path in (target / "wiki").glob("MOCK-*.md")
    }
    assert after_wiki["MOCK-001.md"] > before_wiki["MOCK-001.md"]
    assert after_wiki["MOCK-002.md"] == before_wiki["MOCK-002.md"]
    assert after_wiki["MOCK-003.md"] == before_wiki["MOCK-003.md"]
    changed_wiki_text = (target / "wiki" / "MOCK-001.md").read_text(encoding="utf-8")
    assert "변경 권역" in changed_wiki_text
    assert "- 조사 상태: 조사 완료" in changed_wiki_text
    assert "변경 권역" in (target / "dashboard" / "data.js").read_text(encoding="utf-8")
    workbook = load_workbook(result.outputs.excel, read_only=True, data_only=True)
    rows = list(workbook["Hospitals"].iter_rows(values_only=True))
    assert rows[1][2] == "변경 권역"


def test_five_hospitals_partial_failure_retries_only_incomplete_without_duplicates(tmp_path):
    from openpyxl import Workbook
    from hospital_marketing.ai.mock import MockProvider
    from hospital_marketing.ai.registry import ProviderRegistry
    from hospital_marketing.providers import ProviderRequestError
    from hospital_marketing.repository import Repository

    source = tmp_path / "source"
    source.mkdir()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Hospitals"
    sheet.append(("hospital_id", "hospital_name", "region"))
    for idx in range(1, 6):
        sheet.append((f"H-00{idx}", f"목업 병원 {idx}", f"권역 {idx}"))
    workbook.save(source / "five_hospitals.xlsx")

    target = tmp_path / "target"
    failing = {"H-002": "HTTP 429 rate limit exceeded", "H-004": "일시적 타임아웃"}
    calls = []

    class PartialFailureProvider(MockProvider):
        def collect_public_materials(self, hospital):
            calls.append(hospital.hospital_id)
            if hospital.hospital_id in failing:
                reason = failing.pop(hospital.hospital_id)
                raise ProviderRequestError(reason)
            return super().collect_public_materials(hospital)

    provider = PartialFailureProvider()
    workflow = ImportWorkflow(
        settings_store=SettingsStore(tmp_path / "settings.json"),
        provider_registry=ProviderRegistry({"mock": lambda **_: provider}),
    )

    first = workflow.run(source, target, mock_mode=True)
    assert first.channel_failures == 2
    assert calls == ["H-001", "H-002", "H-003", "H-004", "H-005"]

    saved = Repository(target / "data" / "app.db")
    saved.initialize()
    states = {item.hospital_id: item.status for item in saved.list_hospital_investigations()}
    assert states == {
        "H-001": "completed",
        "H-002": "failed",
        "H-003": "completed",
        "H-004": "failed",
        "H-005": "completed",
    }
    first_h1_materials = len(saved.list_public_materials("H-001"))
    first_h1_channels = len(saved.list_channels("H-001"))
    assert first_h1_materials > 0
    saved.close()

    calls.clear()
    second = workflow.run(source, target, mock_mode=True)
    assert second.channel_failures == 0
    assert calls == ["H-002", "H-004"]

    saved = Repository(target / "data" / "app.db")
    saved.initialize()
    assert {item.status for item in saved.list_hospital_investigations()} == {"completed"}
    assert len(saved.list_public_materials("H-001")) == first_h1_materials
    assert len(saved.list_channels("H-001")) == first_h1_channels
    assert not any(
        row["platform"] == "공개 자료" and row["status"] == "failed"
        for row in saved.list_public_collection_status("H-002")
    )
    saved.close()


def test_legacy_db_without_investigation_table_reuses_evidence_and_retries_missing(tmp_path):
    from openpyxl import Workbook
    from hospital_marketing.ai.mock import MockProvider
    from hospital_marketing.ai.registry import ProviderRegistry
    from hospital_marketing.domain import Channel, Hospital
    from hospital_marketing.repository import Repository

    source = tmp_path / "source"
    source.mkdir()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Hospitals"
    sheet.append(("hospital_id", "hospital_name", "region"))
    sheet.append(("LEG-DONE", "기존 완료 병원", "서울"))
    sheet.append(("LEG-FAIL", "기존 실패 병원", "부산"))
    sheet.append(("LEG-EMPTY", "미수집 병원", "대구"))
    workbook.save(source / "legacy.xlsx")

    target = tmp_path / "target"
    legacy_repo = Repository(target / "data" / "app.db")
    legacy_repo.initialize()
    legacy_repo.upsert_hospital(Hospital("LEG-DONE", "기존 완료 병원", "서울"))
    legacy_repo.upsert_hospital(Hospital("LEG-FAIL", "기존 실패 병원", "부산"))
    legacy_repo.upsert_hospital(Hospital("LEG-EMPTY", "미수집 병원", "대구"))
    legacy_repo.add_auto_channel(Channel("LEG-DONE", "홈페이지", "기존 자동 채널", "https://legacy-done.example.test"))
    legacy_repo.save_public_collection_status("LEG-FAIL", "공개 자료", "failed", "이전 오류")
    legacy_repo.connection.execute("DROP TABLE hospital_investigations")
    legacy_repo.close()

    calls = []

    class TrackingProvider(MockProvider):
        def collect_public_materials(self, hospital):
            calls.append(hospital.hospital_id)
            return super().collect_public_materials(hospital)

    workflow = ImportWorkflow(
        settings_store=SettingsStore(tmp_path / "settings.json"),
        provider_registry=ProviderRegistry({"mock": lambda **_: TrackingProvider()}),
    )
    result = workflow.run(source, target, mock_mode=True)

    assert result.channel_failures == 0
    assert calls == ["LEG-FAIL", "LEG-EMPTY"]
    saved = Repository(target / "data" / "app.db")
    saved.initialize()
    assert {item.status for item in saved.list_hospital_investigations()} == {"completed"}
    assert [c.url for c in saved.list_channels("LEG-DONE")] == ["https://legacy-done.example.test"]
    saved.close()


def test_cancelled_batch_preserves_completed_and_resumes_remaining(tmp_path):
    from threading import Event
    from hospital_marketing.ai.mock import MockProvider
    from hospital_marketing.ai.registry import ProviderRegistry
    from hospital_marketing.repository import Repository

    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    target = tmp_path / "target"
    cancel = Event()
    calls = []

    class CancellingProvider(MockProvider):
        def collect_public_materials(self, hospital):
            calls.append(hospital.hospital_id)
            response = super().collect_public_materials(hospital)
            if hospital.hospital_id == "MOCK-001":
                cancel.set()
            return response

    workflow = ImportWorkflow(
        settings_store=SettingsStore(tmp_path / "settings.json"),
        provider_registry=ProviderRegistry({"mock": lambda **_: CancellingProvider()}),
    )
    first = workflow.run(fixtures / "initial", target, mock_mode=True, cancel_event=cancel)
    assert first.channel_collection_cancelled is True
    assert first.channel_failures == 0
    assert calls == ["MOCK-001"]
    assert (target / "dashboard" / "index.html").is_file()

    saved = Repository(target / "data" / "app.db")
    saved.initialize()
    first_states = {item.hospital_id: item.status for item in saved.list_hospital_investigations()}
    assert first_states == {"MOCK-001": "completed", "MOCK-002": "pending", "MOCK-003": "pending"}
    saved.close()

    calls.clear()
    second = workflow.run(fixtures / "initial", target, mock_mode=True)
    assert second.channel_collection_cancelled is False
    assert calls == ["MOCK-002", "MOCK-003"]
    saved = Repository(target / "data" / "app.db")
    saved.initialize()
    assert {item.status for item in saved.list_hospital_investigations()} == {"completed"}
    saved.close()


def test_unchanged_batch_avoids_ai_and_recovers_missing_shared_outputs_and_logs_safe_timings(tmp_path):
    import logging
    from hospital_marketing.ai.mock import MockProvider
    from hospital_marketing.ai.registry import ProviderRegistry

    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    target = tmp_path / "target"
    ai_calls = []

    class SpyProvider(MockProvider):
        def convert_document_to_markdown(self, source_name, text):
            ai_calls.append(("convert", source_name))
            return super().convert_document_to_markdown(source_name, text)

        def collect_public_materials(self, hospital):
            ai_calls.append(("collect", hospital.hospital_id))
            return super().collect_public_materials(hospital)

        def summarize_hospital(self, hospital):
            ai_calls.append(("summarize_hospital", hospital.hospital_id))
            return super().summarize_hospital(hospital)

        def summarize_script(self, script_text):
            ai_calls.append(("summarize_script", len(script_text)))
            return super().summarize_script(script_text)

    provider = SpyProvider()
    workflow = ImportWorkflow(
        settings_store=SettingsStore(tmp_path / "settings.json"),
        provider_registry=ProviderRegistry({"mock": lambda **_: provider}),
    )
    workflow.run(fixtures / "initial", target, mock_mode=True)
    excel_mtime = (target / "exports" / "marketing.xlsx").stat().st_mtime_ns
    wiki_mtimes = {path.name: path.stat().st_mtime_ns for path in (target / "wiki").glob("MOCK-*.md")}
    ai_calls.clear()
    time.sleep(0.02)

    messages: list[str] = []

    class _ListHandler(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    workflow_logger = logging.getLogger("hospital_marketing.workflow")
    handler = _ListHandler(logging.INFO)
    previous_level = workflow_logger.level
    workflow_logger.addHandler(handler)
    workflow_logger.setLevel(logging.INFO)
    try:
        unchanged = workflow.run(fixtures / "initial", target, mock_mode=True)
    finally:
        workflow_logger.removeHandler(handler)
        workflow_logger.setLevel(previous_level)

    assert ai_calls == []
    assert unchanged.outputs.markdown_files == []
    assert (target / "exports" / "marketing.xlsx").stat().st_mtime_ns == excel_mtime
    assert {path.name: path.stat().st_mtime_ns for path in (target / "wiki").glob("MOCK-*.md")} == wiki_mtimes
    assert any("일괄 조사 단계 소요 시간(초)" in message for message in messages)
    assert all("MOCK-001" not in message for message in messages)

    (target / "exports" / "marketing.xlsx").unlink()
    (target / "dashboard" / "data.js").unlink()
    time.sleep(0.02)
    recovered = workflow.run(fixtures / "initial", target, mock_mode=True)
    assert ai_calls == []
    assert recovered.outputs.markdown_files == []
    assert (target / "exports" / "marketing.xlsx").is_file()
    assert (target / "dashboard" / "data.js").is_file()
    assert {path.name: path.stat().st_mtime_ns for path in (target / "wiki").glob("MOCK-*.md")} == wiki_mtimes


def test_import_folder_reports_each_file_progress(tmp_path):
    from hospital_marketing.importer import ImportService
    from hospital_marketing.repository import Repository

    fixtures = tmp_path / "fixtures"
    build_fixtures(fixtures)
    repository = Repository(tmp_path / "target" / "data" / "app.db")
    repository.initialize()
    progress = []

    ImportService(repository).import_folder(
        fixtures / "initial", on_progress=lambda current, total, name: progress.append((current, total, name))
    )

    assert progress
    assert progress[-1][0] == progress[-1][1]
    assert all(1 <= current <= total for current, total, _ in progress)
    repository.close()

def test_workflow_reports_large_source_warning_without_counting_failure(tmp_path):
    from hospital_marketing.documents.size_warnings import LARGE_SOURCE_FILE_THRESHOLD_BYTES

    source = tmp_path / "source"
    source.mkdir()
    (source / "large.txt").write_text("x" * (LARGE_SOURCE_FILE_THRESHOLD_BYTES + 1), encoding="utf-8")
    target = tmp_path / "target"
    result = ImportWorkflow(settings_store=SettingsStore(tmp_path / "settings.json")).run(
        source,
        target,
        enabled_extensions=(".txt",),
    )

    warning = next(issue for issue in result.report.issues if issue.code == "large_source_file")
    saved_report = json.loads((target / "reports" / "last-import.json").read_text(encoding="utf-8"))
    saved_warning = next(issue for issue in saved_report["issues"] if issue["code"] == "large_source_file")
    assert warning.file_name == "large.txt"
    assert "넘을 수 있습니다" in warning.message
    assert result.report.files_failed == 0
    assert saved_warning == {
        "file_name": warning.file_name,
        "sheet": None,
        "row": None,
        "field": None,
        "code": "large_source_file",
        "message": warning.message,
    }
