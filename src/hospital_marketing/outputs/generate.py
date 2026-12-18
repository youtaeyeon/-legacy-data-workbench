from __future__ import annotations

from dataclasses import dataclass
from html import unescape
from pathlib import Path
from collections.abc import Callable, Sequence

from ..ai.base import AIProvider
from ..ai.mock import MockProvider
from ..repository import Repository
from ..report import ImportReport
from .dashboard import render_dashboard
from .excel import export_marketing_excel
from .scripts import generate_scripts
from .markdown import render_hospital_markdown


@dataclass(frozen=True)
class OutputManifest:
    markdown_files: list[Path]
    dashboard: Path
    excel: Path


def generate_outputs(
    repository: Repository,
    target_dir: Path,
    provider: AIProvider | None = None,
    *,
    registered_products: Sequence[str] | None = None,
    import_report: ImportReport | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
    reuse_summaries: bool = False,
    should_persist_summaries: Callable[[], bool] | None = None,
    hospital_ids: Sequence[str] | None = None,
    refresh_shared: bool = True,
    refresh_summary_ids: Sequence[str] | None = None,
) -> OutputManifest:
    # Kept as an ignored compatibility argument for callers from older releases.
    del registered_products
    target_dir = Path(target_dir)
    wiki_dir = target_dir / "wiki"
    wiki_dir.mkdir(parents=True, exist_ok=True)
    provider = provider or MockProvider()
    markdown_files: list[Path] = []
    selected_ids = None if hospital_ids is None else set(hospital_ids)
    refresh_ids = set(refresh_summary_ids or ())
    has_missing_scripts_index = bool(repository.list_scripts()) and not (target_dir / "scripts" / "index.json").is_file()
    script_entries = (
        generate_scripts(repository, target_dir, selected_ids)
        if selected_ids is None or selected_ids or has_missing_scripts_index
        else []
    )
    scripts_by_hospital: dict[str, list[dict]] = {}
    for entry in script_entries:
        scripts_by_hospital.setdefault(entry["hospital_id"], []).append(entry)
    hospitals = repository.list_hospitals()
    if selected_ids is not None:
        hospitals = [hospital for hospital in hospitals if hospital.hospital_id in selected_ids]
    for index, hospital in enumerate(hospitals, 1):
        if on_progress:
            on_progress(index, len(hospitals), hospital.hospital_name)
        path = wiki_dir / f"{hospital.hospital_id}.md"
        summary = (
            repository.get_hospital_summary(hospital.hospital_id)
            if reuse_summaries and hospital.hospital_id not in refresh_ids
            else None
        )
        if reuse_summaries and hospital.hospital_id not in refresh_ids and summary is None and path.is_file():
            existing_lines = path.read_text(encoding="utf-8").splitlines()
            summary_line = next((line for line in existing_lines[2:] if line.startswith("> ")), None)
            if summary_line is not None:
                summary = unescape(summary_line[2:])
        if summary is None:
            summary = provider.summarize_hospital(hospital)
        if should_persist_summaries is None or should_persist_summaries():
            repository.save_hospital_summary(hospital.hospital_id, summary)
        content = render_hospital_markdown(
            hospital,
            repository.list_deliveries(hospital.hospital_id),
            repository.list_materials(hospital.hospital_id),
            repository.list_channels(hospital.hospital_id),
            repository.list_contents(hospital.hospital_id),
            provider,
            scripts=scripts_by_hospital.get(hospital.hospital_id, []),
            channel_candidates=[dict(row) for row in repository.list_channel_candidates(hospital.hospital_id, "pending")],
            hospital_summary=summary,
            public_materials=repository.list_public_materials(hospital.hospital_id),
            collection_statuses=[dict(row) for row in repository.list_public_collection_status(hospital.hospital_id)],
            investigation=repository.get_hospital_investigation(hospital.hospital_id),
        )
        path.write_text(content, encoding="utf-8")
        markdown_files.append(path)
    dashboard = target_dir / "dashboard" / "index.html"
    excel = target_dir / "exports" / "marketing.xlsx"
    if refresh_shared:
        dashboard = render_dashboard(
            repository,
            dashboard,
            import_report=import_report,
        )
        excel = export_marketing_excel(repository, excel)
    return OutputManifest(markdown_files, dashboard, excel)
