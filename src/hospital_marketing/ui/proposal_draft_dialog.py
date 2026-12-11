from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets

from ..domain import Hospital, HospitalReview
from ..outputs.dashboard import refresh_dashboard
from ..proposals import (
    PROPOSAL_NOTICE,
    REVIEW_STATUS_LABELS,
    ProposalDraft,
    SavedProposalFiles,
    build_hospital_proposal_draft,
    safe_proposal_stem,
    save_proposal_files,
)
from ..repository import Repository


class ProposalDraftDialog(QtWidgets.QDialog):
    """Review hospital summary/memo/excluded channels and create an editable proposal draft."""

    def __init__(
        self,
        target_dir: Path,
        *,
        provider: object | None = None,
        open_path: Callable[[Path], None] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.target_dir = Path(target_dir)
        self.provider = provider
        self.open_path = open_path or self._open_local_path
        self._hospitals: list[Hospital] = []
        self.last_draft: ProposalDraft | None = None
        self.saved_files: SavedProposalFiles | None = None

        self.setWindowTitle("병원 검토 및 마케팅 제안서 초안 생성")
        self.resize(1040, 740)
        self.setStyleSheet("""
            QDialog { background: #f3eee2; color: #000000; }
            QLabel { color: #000000; }
            QGroupBox {
                border: 1px solid rgba(9,34,63,0.2);
                border-radius: 6px;
                margin-top: 10px;
                padding: 14px 12px 10px;
                font-weight: 600;
                color: #000000;
            }
            QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 6px; color: #000000; }
            QComboBox, QPlainTextEdit, QListWidget {
                border: 1px solid rgba(9,34,63,0.25);
                border-radius: 4px;
                background: #ffffff;
                color: #000000;
            }
            QPushButton {
                min-height: 34px;
                border: 1px solid rgba(9,34,63,0.2);
                border-radius: 4px;
                padding: 4px 12px;
                background: #faf7ee;
                color: #09223f;
            }
            QPushButton:hover { background: #e9e3d3; }
            QPushButton:disabled { color: #7a7f83; background: #e9e3d3; }
            QPushButton#generate_proposal_button:enabled {
                background: #09223f;
                color: #f3eee2;
                font-weight: 700;
            }
            QPushButton#save_proposal_button:enabled {
                background: #245c9e;
                color: #ffffff;
                font-weight: 600;
            }
        """)

        layout = QtWidgets.QVBoxLayout(self)
        intro = QtWidgets.QLabel(PROPOSAL_NOTICE)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        hospital_row = QtWidgets.QHBoxLayout()
        hospital_label = QtWidgets.QLabel("대상 병원")
        self.hospital_combo = QtWidgets.QComboBox()
        self.hospital_combo.setObjectName("proposal_hospital_combo")
        self.hospital_combo.currentIndexChanged.connect(self._on_hospital_changed)
        hospital_row.addWidget(hospital_label)
        hospital_row.addWidget(self.hospital_combo, 1)
        layout.addLayout(hospital_row)

        splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)

        # Left: Internal Review pane
        review_box = QtWidgets.QGroupBox("1. 내부 검토 내용")
        review_layout = QtWidgets.QVBoxLayout(review_box)

        review_layout.addWidget(QtWidgets.QLabel("병원 요약"))
        self.summary_edit = QtWidgets.QPlainTextEdit()
        self.summary_edit.setObjectName("proposal_summary_edit")
        self.summary_edit.setMaximumHeight(95)
        review_layout.addWidget(self.summary_edit)

        review_layout.addWidget(QtWidgets.QLabel("기획 메모"))
        self.memo_edit = QtWidgets.QPlainTextEdit()
        self.memo_edit.setObjectName("proposal_memo_edit")
        self.memo_edit.setMaximumHeight(110)
        self.memo_edit.setPlaceholderText("예: 신규 환자 상담 전환 강화, 원장님 Q&A 숏폼 중심 제안")
        review_layout.addWidget(self.memo_edit)

        status_row = QtWidgets.QHBoxLayout()
        status_row.addWidget(QtWidgets.QLabel("내부 검토 상태"))
        self.review_status_combo = QtWidgets.QComboBox()
        self.review_status_combo.setObjectName("proposal_review_status_combo")
        for key, label in REVIEW_STATUS_LABELS.items():
            self.review_status_combo.addItem(label, key)
        status_row.addWidget(self.review_status_combo, 1)
        review_layout.addLayout(status_row)

        review_layout.addWidget(
            QtWidgets.QLabel("반영할 공식 채널 (체크 해제 시 초안·출처에서 제외)")
        )
        self.channel_list = QtWidgets.QListWidget()
        self.channel_list.setObjectName("proposal_channel_list")
        review_layout.addWidget(self.channel_list, 1)

        review_buttons = QtWidgets.QHBoxLayout()
        self.save_review_button = QtWidgets.QPushButton("검토 내용 저장")
        self.save_review_button.setObjectName("save_review_button")
        self.save_review_button.clicked.connect(self._save_review_clicked)
        self.generate_button = QtWidgets.QPushButton("제안서 초안 생성")
        self.generate_button.setObjectName("generate_proposal_button")
        self.generate_button.clicked.connect(self._generate_draft_clicked)
        review_buttons.addWidget(self.save_review_button)
        review_buttons.addWidget(self.generate_button, 1)
        review_layout.addLayout(review_buttons)

        # Right: Editable Proposal Draft pane
        draft_box = QtWidgets.QGroupBox("2. 편집 가능한 병원 마케팅 제안서 초안")
        draft_layout = QtWidgets.QVBoxLayout(draft_box)
        self.draft_editor = QtWidgets.QPlainTextEdit()
        self.draft_editor.setObjectName("proposal_draft_editor")
        self.draft_editor.setPlaceholderText(
            "왼쪽에서 내부 검토 내용을 확인한 뒤 '제안서 초안 생성'을 누르면 편집 가능한 제안서 초안이 채워집니다."
        )
        draft_layout.addWidget(self.draft_editor, 1)

        export_buttons = QtWidgets.QHBoxLayout()
        self.save_files_button = QtWidgets.QPushButton("초안 저장 (.md · .docx)")
        self.save_files_button.setObjectName("save_proposal_button")
        self.save_files_button.clicked.connect(self._save_files_clicked)
        self.open_docx_button = QtWidgets.QPushButton("Word 파일 열기")
        self.open_docx_button.setObjectName("open_proposal_docx_button")
        self.open_docx_button.setEnabled(False)
        self.open_docx_button.clicked.connect(self._open_saved_docx)
        self.open_md_button = QtWidgets.QPushButton("Markdown 열기")
        self.open_md_button.setObjectName("open_proposal_md_button")
        self.open_md_button.setEnabled(False)
        self.open_md_button.clicked.connect(self._open_saved_md)
        export_buttons.addWidget(self.save_files_button)
        export_buttons.addWidget(self.open_docx_button)
        export_buttons.addWidget(self.open_md_button)
        draft_layout.addLayout(export_buttons)

        splitter.addWidget(review_box)
        splitter.addWidget(draft_box)
        splitter.setSizes([410, 610])
        layout.addWidget(splitter, 1)

        bottom_row = QtWidgets.QHBoxLayout()
        self.status_label = QtWidgets.QLabel("")
        self.status_label.setObjectName("proposal_status_label")
        self.status_label.setWordWrap(True)
        self.close_button = QtWidgets.QPushButton("닫기")
        self.close_button.clicked.connect(self.accept)
        bottom_row.addWidget(self.status_label, 1)
        bottom_row.addWidget(self.close_button)
        layout.addLayout(bottom_row)

        self._load_hospitals()

    def _open_repository(self) -> Repository:
        repository = Repository(self.target_dir / "data" / "app.db")
        repository.initialize()
        return repository

    def _load_hospitals(self) -> None:
        db_path = self.target_dir / "data" / "app.db"
        self.hospital_combo.blockSignals(True)
        self.hospital_combo.clear()
        self._hospitals = []
        if db_path.is_file():
            repository = self._open_repository()
            try:
                self._hospitals = repository.list_hospitals()
            finally:
                repository.close()
        for hospital in self._hospitals:
            region = f" · {hospital.region}" if hospital.region else ""
            self.hospital_combo.addItem(f"{hospital.hospital_name}{region} ({hospital.hospital_id})", hospital.hospital_id)
        self.hospital_combo.blockSignals(False)

        has_hospitals = bool(self._hospitals)
        for widget in (
            self.hospital_combo,
            self.summary_edit,
            self.memo_edit,
            self.review_status_combo,
            self.channel_list,
            self.save_review_button,
            self.generate_button,
            self.draft_editor,
            self.save_files_button,
        ):
            widget.setEnabled(has_hospitals)
        if not has_hospitals:
            self.status_label.setText(
                "등록된 병원이 없습니다. 먼저 원본 파일을 가져오거나 '공식 홈페이지·SNS 탐색'에서 병원을 등록해 주세요."
            )
            return
        self._on_hospital_changed(0)

    def _current_hospital_id(self) -> str | None:
        index = self.hospital_combo.currentIndex()
        if index < 0:
            return None
        value = self.hospital_combo.itemData(index)
        return str(value) if value else None

    def _on_hospital_changed(self, _index: int) -> None:
        hospital_id = self._current_hospital_id()
        if not hospital_id:
            return
        repository = self._open_repository()
        try:
            review = repository.get_hospital_review(hospital_id)
            channels = repository.list_channels(hospital_id)
            candidates = repository.list_channel_candidates(hospital_id, "pending")
        finally:
            repository.close()

        self.summary_edit.setPlainText(review.summary)
        self.memo_edit.setPlainText(review.planning_memo)
        status_index = self.review_status_combo.findData(review.review_status)
        self.review_status_combo.setCurrentIndex(status_index if status_index >= 0 else 0)

        excluded_set = set(review.excluded_channels)
        self.channel_list.clear()
        seen_urls: set[str] = set()
        for channel in channels:
            if channel.url in seen_urls:
                continue
            seen_urls.add(channel.url)
            item = QtWidgets.QListWidgetItem(f"{channel.platform} · {channel.channel_name} ({channel.url})")
            item.setFlags(item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                QtCore.Qt.CheckState.Unchecked if channel.url in excluded_set else QtCore.Qt.CheckState.Checked
            )
            item.setData(QtCore.Qt.ItemDataRole.UserRole, channel.url)
            self.channel_list.addItem(item)
        for candidate in candidates:
            url = str(candidate["url"] or "")
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            item = QtWidgets.QListWidgetItem(
                f"[확인 필요] {candidate['platform']} · {candidate['channel_name']} ({url})"
            )
            item.setFlags(item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                QtCore.Qt.CheckState.Unchecked if url in excluded_set else QtCore.Qt.CheckState.Checked
            )
            item.setData(QtCore.Qt.ItemDataRole.UserRole, url)
            self.channel_list.addItem(item)

        stem = safe_proposal_stem(hospital_id)
        md_path = self.target_dir / "proposals" / f"{stem}_proposal.md"
        docx_path = self.target_dir / "proposals" / f"{stem}_proposal.docx"
        if md_path.is_file():
            self.draft_editor.setPlainText(md_path.read_text(encoding="utf-8"))
            self.saved_files = SavedProposalFiles(md_path, docx_path if docx_path.is_file() else None)
            self.open_md_button.setEnabled(True)
            self.open_docx_button.setEnabled(docx_path.is_file())
            self.status_label.setText(
                f"저장된 초안({md_path.name})을 불러왔습니다. 최신 검토를 반영하려면 '제안서 초안 생성'을 누르세요."
            )
        else:
            self.draft_editor.clear()
            self.saved_files = None
            self.open_md_button.setEnabled(False)
            self.open_docx_button.setEnabled(False)
            self.status_label.setText("내부 검토 내용을 확인한 뒤 '제안서 초안 생성'을 눌러 주세요.")

    def _collect_review(self, hospital_id: str) -> HospitalReview:
        excluded: list[str] = []
        for row in range(self.channel_list.count()):
            item = self.channel_list.item(row)
            if item.checkState() == QtCore.Qt.CheckState.Unchecked:
                url = str(item.data(QtCore.Qt.ItemDataRole.UserRole) or "").strip()
                if url:
                    excluded.append(url)
        status = str(self.review_status_combo.currentData() or "not_started")
        return HospitalReview(
            hospital_id=hospital_id,
            summary=self.summary_edit.toPlainText().strip(),
            planning_memo=self.memo_edit.toPlainText().strip(),
            review_status=status,
            excluded_channels=tuple(excluded),
        )

    def _persist_review(self, repository: Repository, hospital_id: str) -> HospitalReview:
        saved = repository.save_hospital_review(self._collect_review(hospital_id))
        try:
            refresh_dashboard(repository, self.target_dir)
        except OSError:
            pass
        return saved

    def _save_review_clicked(self) -> None:
        hospital_id = self._current_hospital_id()
        if not hospital_id:
            return
        repository = self._open_repository()
        try:
            saved = self._persist_review(repository, hospital_id)
        finally:
            repository.close()
        self.status_label.setText(
            f"내부 검토 내용을 저장했습니다 (제외 채널 {len(saved.excluded_channels)}개 · 대시보드 갱신 완료)."
        )

    def _generate_draft_clicked(self) -> None:
        hospital_id = self._current_hospital_id()
        if not hospital_id:
            return
        repository = self._open_repository()
        try:
            saved_review = self._persist_review(repository, hospital_id)
            draft = build_hospital_proposal_draft(
                repository,
                hospital_id,
                review=saved_review,
                provider=self.provider,
            )
        finally:
            repository.close()
        self.last_draft = draft
        self.draft_editor.setPlainText(draft.markdown)
        self.status_label.setText(
            f"{draft.hospital_name} 제안서 초안을 생성했습니다 "
            f"(활성 채널 {len(draft.active_channels)}개 · 확인 사실 {len(draft.verified_facts)}건 · "
            f"참고 출처 {len(draft.sources)}개 · 제외 채널 {len(draft.excluded_channel_urls)}개). "
            "내용을 편집한 뒤 저장하세요."
        )

    def _save_files_clicked(self) -> None:
        hospital_id = self._current_hospital_id()
        if not hospital_id:
            return
        text = self.draft_editor.toPlainText()
        if not text.strip():
            self.status_label.setText("저장할 초안 내용이 비어 있습니다. 먼저 '제안서 초안 생성'을 눌러 주세요.")
            return
        repository = self._open_repository()
        try:
            self._persist_review(repository, hospital_id)
        finally:
            repository.close()
        saved = save_proposal_files(self.target_dir, hospital_id, text, export_docx=True)
        self.saved_files = saved
        self.open_md_button.setEnabled(saved.markdown_path.is_file())
        self.open_docx_button.setEnabled(bool(saved.docx_path and saved.docx_path.is_file()))
        self.status_label.setText(
            f"편집 가능한 제안서 초안을 저장했습니다: {saved.markdown_path.name}, "
            f"{saved.docx_path.name if saved.docx_path else ''} ({saved.markdown_path.parent})"
        )

    def _open_saved_docx(self) -> None:
        if self.saved_files and self.saved_files.docx_path and self.saved_files.docx_path.is_file():
            self.open_path(self.saved_files.docx_path)

    def _open_saved_md(self) -> None:
        if self.saved_files and self.saved_files.markdown_path.is_file():
            self.open_path(self.saved_files.markdown_path)

    @staticmethod
    def _open_local_path(path: Path) -> None:
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(path.resolve())))
