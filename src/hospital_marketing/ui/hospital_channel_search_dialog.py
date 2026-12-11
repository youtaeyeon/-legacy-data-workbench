from __future__ import annotations

from pathlib import Path
from threading import Event

from PySide6 import QtCore, QtGui, QtWidgets

from ..ai.mock import MockProvider
from ..channel_discovery import (
    ChannelCandidate,
    ChannelSearchComparison,
    ChannelSearchResult,
    HospitalRegistrationResult,
    SEARCH_STATUS_ACCESS_RESTRICTED,
    SEARCH_STATUS_CANCELLED,
    SEARCH_STATUS_FAILED,
    SEARCH_STATUS_FOUND,
    SEARCH_STATUS_NOT_FOUND,
    SEARCH_STATUS_UNCERTAIN,
    compare_candidates_with_existing,
    match_existing_hospitals,
    register_hospital_with_channels,
    search_hospital_channels,
)
from ..domain import Channel, Hospital
from ..outputs.dashboard import refresh_dashboard
from ..outputs.generate import generate_outputs
from ..repository import Repository


DECISION_REGISTER = "register"
DECISION_PENDING = "pending"
DECISION_EXCLUDE = "exclude"

DECISION_OPTIONS: tuple[tuple[str, str], ...] = (
    (DECISION_REGISTER, "공식 채널로 등록"),
    (DECISION_PENDING, "확인 필요 후보로 저장"),
    (DECISION_EXCLUDE, "제외"),
)

_BADGE_STYLES = {
    "idle": ("대기", "#e9e3d3", "#09223f"),
    "searching": ("검색 중", "#dce8f7", "#09223f"),
    SEARCH_STATUS_FOUND: ("후보 발견", "#d9ead3", "#1e4620"),
    SEARCH_STATUS_UNCERTAIN: ("불확실 후보 확인 필요", "#fce5cd", "#7f4a00"),
    SEARCH_STATUS_NOT_FOUND: ("미발견", "#e9e3d3", "#3d444b"),
    SEARCH_STATUS_ACCESS_RESTRICTED: ("접근 제한", "#fde2e2", "#8b1e1e"),
    SEARCH_STATUS_FAILED: ("검색 실패", "#f4cccc", "#7a1414"),
    SEARCH_STATUS_CANCELLED: ("검색 취소", "#e9e3d3", "#3d444b"),
}


class _HospitalChannelSearchWorker(QtCore.QObject):
    finished = QtCore.Signal(object)

    def __init__(self, provider: object, hospital: Hospital, cancel_event: Event):
        super().__init__()
        self.provider = provider
        self.hospital = hospital
        self.cancel_event = cancel_event

    @QtCore.Slot()
    def run(self) -> None:
        if self.cancel_event.is_set():
            self.finished.emit(
                ChannelSearchResult(SEARCH_STATUS_CANCELLED, message="검색을 취소했습니다.")
            )
            return
        try:
            result = search_hospital_channels(self.provider, self.hospital)
        except Exception:
            result = ChannelSearchResult(
                SEARCH_STATUS_FAILED,
                message="온라인 채널을 검색하지 못했습니다. 잠시 후 다시 시도해 주세요.",
            )
        if self.cancel_event.is_set():
            self.finished.emit(
                ChannelSearchResult(SEARCH_STATUS_CANCELLED, message="검색을 취소했습니다.")
            )
            return
        self.finished.emit(result)


def _format_location(hospital: Hospital) -> str:
    parts = [part for part in (hospital.region, hospital.address) if part]
    return " · ".join(parts) if parts else "지역·주소 미입력"


class HospitalChannelSearchDialog(QtWidgets.QDialog):
    """Search public hospital channels, review evidence/status, and confirm registration.

    Search alone never inserts a hospital into the database. Only explicit
    confirmation via the registration action persists the hospital and its
    confirmed/pending channels.
    """

    def __init__(
        self,
        provider: object,
        hospital_name: str,
        *,
        region: str = "",
        address: str = "",
        target_dir: Path | None = None,
        registered_products: tuple[str, ...] = (),
        parent=None,
    ):
        super().__init__(parent)
        self.provider = provider
        self.target_dir = Path(target_dir) if target_dir is not None else None
        self.registered_products = tuple(registered_products)
        self.cancel_event = Event()
        self._worker_thread: QtCore.QThread | None = None
        self._worker: _HospitalChannelSearchWorker | None = None
        self._is_searching = False
        self._close_when_finished = False
        self._candidates: list[ChannelCandidate] = []
        self._decisions: list[str] = []
        self._existing_channels: list[Channel] = []
        self._candidate_is_existing: list[bool] = []
        self._search_result: ChannelSearchResult | None = None
        self._registration_result: HospitalRegistrationResult | None = None

        self.setWindowTitle("공식 홈페이지·SNS 탐색 및 병원 등록")
        self.resize(1120, 660)
        self.setStyleSheet("""
            QDialog { background: #f3eee2; color: #000000; }
            QLabel { color: #000000; }
            QLabel#hospital_name_label, QLabel#hospital_region_label, QLabel#hospital_address_label {
                color: #000000;
                font-weight: 600;
            }
            QLabel#search_progress_label { color: #000000; font-weight: 600; }
            QLineEdit {
                min-height: 32px;
                border: 1px solid rgba(9,34,63,0.25);
                border-radius: 4px;
                padding: 4px 8px;
                background: #ffffff;
                color: #000000;
            }
            QComboBox {
                min-height: 30px;
                border: 1px solid rgba(9,34,63,0.25);
                border-radius: 4px;
                padding: 2px 8px;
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
            QPushButton#hospital_channel_search_button:enabled {
                background: #09223f;
                color: #f3eee2;
                font-weight: 700;
            }
            QPushButton#register_hospital_button:enabled {
                background: #245c9e;
                color: #ffffff;
                font-weight: 600;
            }
            QProgressBar#search_progress {
                color: #000000;
                text-align: center;
                border: 1px solid rgba(9,34,63,0.2);
                border-radius: 5px;
                background: #faf7ee;
            }
            QProgressBar#search_progress::chunk {
                background: #245c9e;
                border-radius: 4px;
            }
            QTableWidget {
                background: #ffffff;
                color: #000000;
                gridline-color: #d8d4c8;
            }
            QHeaderView::section {
                background: #e9e3d3;
                color: #000000;
                padding: 6px;
                border: 1px solid #d8d4c8;
                font-weight: 600;
            }
        """)

        layout = QtWidgets.QVBoxLayout(self)
        intro = QtWidgets.QLabel(
            "병원명과 지역·주소를 기준으로 공식 홈페이지, 유튜브, 인스타그램, 스레드 후보와 판단 근거를 찾습니다. "
            "불확실한 후보는 직접 확인한 뒤 등록할 수 있으며, 등록 버튼을 누르기 전에는 DB에 저장되지 않습니다."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form_grid = QtWidgets.QGridLayout()
        self.hospital_name_label = QtWidgets.QLabel("병원명")
        self.hospital_name_label.setObjectName("hospital_name_label")
        self.hospital_name_label.setStyleSheet("color: #000000;")
        self.hospital_name_edit = QtWidgets.QLineEdit(hospital_name)
        self.hospital_name_edit.setObjectName("hospital_name_edit")
        self.hospital_name_edit.setAccessibleName("탐색할 병원명")
        self.hospital_name_edit.setPlaceholderText("예: 목업 병원")
        self.hospital_name_edit.setStyleSheet("color: #000000; background: #ffffff;")
        self.hospital_name_label.setBuddy(self.hospital_name_edit)

        self.region_label = QtWidgets.QLabel("지역")
        self.region_label.setObjectName("hospital_region_label")
        self.region_label.setStyleSheet("color: #000000;")
        self.region_edit = QtWidgets.QLineEdit(region)
        self.region_edit.setObjectName("hospital_region_edit")
        self.region_edit.setAccessibleName("병원 지역")
        self.region_edit.setPlaceholderText("예: 서울 강남구 (동명 병원 구분)")
        self.region_edit.setStyleSheet("color: #000000; background: #ffffff;")
        self.region_label.setBuddy(self.region_edit)

        self.address_label = QtWidgets.QLabel("주소")
        self.address_label.setObjectName("hospital_address_label")
        self.address_label.setStyleSheet("color: #000000;")
        self.address_edit = QtWidgets.QLineEdit(address)
        self.address_edit.setObjectName("hospital_address_edit")
        self.address_edit.setAccessibleName("병원 주소")
        self.address_edit.setPlaceholderText("예: 서울특별시 강남구 테헤란로 101 (지점 구분)")
        self.address_edit.setStyleSheet("color: #000000; background: #ffffff;")
        self.address_label.setBuddy(self.address_edit)

        self.search_button = QtWidgets.QPushButton("탐색")
        self.search_button.setObjectName("hospital_channel_search_button")
        self.search_button.setDefault(True)
        self.search_button.clicked.connect(self._start_search)

        form_grid.addWidget(self.hospital_name_label, 0, 0)
        form_grid.addWidget(self.hospital_name_edit, 0, 1)
        form_grid.addWidget(self.region_label, 0, 2)
        form_grid.addWidget(self.region_edit, 0, 3)
        form_grid.addWidget(self.search_button, 0, 4)
        form_grid.addWidget(self.address_label, 1, 0)
        form_grid.addWidget(self.address_edit, 1, 1, 1, 4)
        form_grid.setColumnStretch(1, 2)
        form_grid.setColumnStretch(3, 1)
        layout.addLayout(form_grid)

        match_row = QtWidgets.QHBoxLayout()
        match_label = QtWidgets.QLabel("등록 대상")
        self.match_target_combo = QtWidgets.QComboBox()
        self.match_target_combo.setObjectName("hospital_match_target_combo")
        self.match_target_combo.addItem("새 병원으로 등록 (별도 지점)", "")
        self.match_notice_label = QtWidgets.QLabel("")
        self.match_notice_label.setObjectName("hospital_match_notice_label")
        self.match_notice_label.setWordWrap(True)
        match_row.addWidget(match_label)
        match_row.addWidget(self.match_target_combo, 1)
        layout.addLayout(match_row)
        layout.addWidget(self.match_notice_label)

        control_row = QtWidgets.QHBoxLayout()
        self.result_status_badge = QtWidgets.QLabel("대기")
        self.result_status_badge.setObjectName("search_status_badge")
        self.result_status_badge.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self._set_status_badge("idle")
        control_row.addWidget(self.result_status_badge)

        self.status_label = QtWidgets.QLabel("병원명을 입력하고 탐색을 누르면 후보 링크와 공식 채널 판단 근거를 보여 줍니다.")
        self.status_label.setObjectName("search_status_label")
        self.status_label.setWordWrap(True)
        control_row.addWidget(self.status_label, 1)

        self.cancel_button = QtWidgets.QPushButton("취소")
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel_search)
        control_row.addWidget(self.cancel_button)
        layout.addLayout(control_row)

        self.search_progress_label = QtWidgets.QLabel("")
        self.search_progress_label.setObjectName("search_progress_label")
        self.search_progress_label.setVisible(False)
        layout.addWidget(self.search_progress_label)

        self.search_progress = QtWidgets.QProgressBar()
        self.search_progress.setObjectName("search_progress")
        self.search_progress.setRange(0, 0)
        self.search_progress.setTextVisible(False)
        self.search_progress.setMinimumHeight(14)
        self.search_progress.setVisible(False)
        layout.addWidget(self.search_progress)

        self.restrictions_label = QtWidgets.QLabel("")
        self.restrictions_label.setObjectName("search_restrictions_label")
        self.restrictions_label.setWordWrap(True)
        self.restrictions_label.setVisible(False)
        self.restrictions_label.setStyleSheet(
            "QLabel { background: #fde2e2; color: #8b1e1e; border-radius: 4px; padding: 6px 10px; }"
        )
        layout.addWidget(self.restrictions_label)

        self.existing_channels_label = QtWidgets.QLabel("")
        self.existing_channels_label.setObjectName("existing_channels_label")
        self.existing_channels_label.setWordWrap(True)
        self.existing_channels_label.setVisible(False)
        self.existing_channels_label.setStyleSheet(
            "QLabel { background: #dce8f7; color: #09223f; border-radius: 4px; padding: 6px 10px; }"
        )
        layout.addWidget(self.existing_channels_label)

        self.table = QtWidgets.QTableWidget(0, 8)
        self.table.setObjectName("hospital_channel_candidates_table")
        self.table.setHorizontalHeaderLabels(["채널", "이름", "링크", "근거", "확신도", "상태", "등록 처리", "구분"])
        self.table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.table.cellDoubleClicked.connect(self._open_link)
        layout.addWidget(self.table)

        footer_row = QtWidgets.QHBoxLayout()
        footer_row.addStretch(1)
        self.register_button = QtWidgets.QPushButton("병원·선택 채널 등록")
        self.register_button.setObjectName("register_hospital_button")
        self.register_button.setAutoDefault(False)
        self.register_button.clicked.connect(self._register_hospital)
        footer_row.addWidget(self.register_button)
        self.close_button = QtWidgets.QPushButton("닫기")
        self.close_button.setAutoDefault(False)
        self.close_button.clicked.connect(self.accept)
        footer_row.addWidget(self.close_button)
        layout.addLayout(footer_row)

        self.hospital_name_edit.textChanged.connect(self._refresh_existing_matches)
        self.region_edit.textChanged.connect(self._refresh_existing_matches)
        self.address_edit.textChanged.connect(self._refresh_existing_matches)
        self.match_target_combo.currentIndexChanged.connect(self._on_match_target_changed)
        self._refresh_existing_matches()
        if not hospital_name.strip():
            self.hospital_name_edit.setFocus()

    @property
    def candidates(self) -> tuple[ChannelCandidate, ...]:
        return tuple(self._candidates)

    @property
    def search_result(self) -> ChannelSearchResult | None:
        return self._search_result

    @property
    def registration_result(self) -> HospitalRegistrationResult | None:
        return self._registration_result

    def candidate_decision(self, row: int) -> str:
        return self._decisions[row]

    def set_candidate_decision(self, row: int, decision: str) -> None:
        combo = self.table.cellWidget(row, 6)
        if isinstance(combo, QtWidgets.QComboBox):
            index = combo.findData(decision)
            if index >= 0:
                combo.setCurrentIndex(index)

    def _set_status_badge(self, status_key: str) -> None:
        label, background, foreground = _BADGE_STYLES.get(status_key, _BADGE_STYLES["idle"])
        self.result_status_badge.setText(label)
        self.result_status_badge.setStyleSheet(
            f"QLabel {{ background: {background}; color: {foreground}; border-radius: 10px; "
            "padding: 4px 10px; font-weight: 700; }"
        )

    def _refresh_existing_matches(self, *, render_candidates: bool = True) -> None:
        previous_selected = str(self.match_target_combo.currentData() or "")
        self.match_target_combo.blockSignals(True)
        self.match_target_combo.clear()
        self.match_target_combo.addItem("새 병원으로 등록 (별도 지점)", "")

        if self.target_dir is None:
            self.match_notice_label.setText(
                "Target · 결과 저장 폴더를 지정하면 확인한 병원과 공식 채널을 DB에 바로 등록할 수 있습니다."
            )
            self.match_target_combo.blockSignals(False)
            self._update_existing_channel_comparison()
            return

        db_path = self.target_dir / "data" / "app.db"
        hospital_name = self.hospital_name_edit.text().strip()
        region = self.region_edit.text().strip() or None
        address = self.address_edit.text().strip() or None
        if not hospital_name or not db_path.is_file():
            self.match_notice_label.setText("새 병원으로 등록됩니다. 동명 병원·지점이 있다면 지역·주소를 함께 입력하세요.")
            self.match_target_combo.blockSignals(False)
            self._update_existing_channel_comparison()
            return

        repository = Repository(db_path)
        try:
            repository.initialize()
            match = match_existing_hospitals(repository, hospital_name, region, address)
        finally:
            repository.close()

        for existing in match.same_name_hospitals:
            label = f"기존 병원 업데이트: {existing.hospital_name} ({_format_location(existing)}) · {existing.hospital_id}"
            self.match_target_combo.addItem(label, existing.hospital_id)

        if match.exact_match is not None:
            idx = self.match_target_combo.findData(match.exact_match.hospital_id)
            if idx >= 0:
                self.match_target_combo.setCurrentIndex(idx)
            self.match_notice_label.setText(
                f"기존 병원과 일치합니다: {match.exact_match.hospital_name} "
                f"({_format_location(match.exact_match)}) · {match.exact_match.hospital_id}"
            )
        elif match.needs_location_disambiguation:
            self.match_notice_label.setText(
                f"동명 병원 {len(match.same_name_hospitals)}곳이 이미 등록되어 있습니다. "
                "지점을 구분하려면 지역·주소를 입력하거나 기존 병원을 선택하세요."
            )
        elif match.same_name_hospitals:
            if previous_selected:
                idx = self.match_target_combo.findData(previous_selected)
                if idx >= 0:
                    self.match_target_combo.setCurrentIndex(idx)
            self.match_notice_label.setText(
                f"동명 병원 {len(match.same_name_hospitals)}곳이 있습니다. "
                "입력한 지역·주소 기준으로 별도 지점으로 등록하거나 위 목록에서 기존 병원을 선택할 수 있습니다."
            )
        else:
            self.match_notice_label.setText("새 병원으로 등록할 수 있습니다.")
        self.match_target_combo.blockSignals(False)
        self._update_existing_channel_comparison()
        if render_candidates and self._candidates and len(self._decisions) == len(self._candidates):
            self._render_candidates()

    def _on_match_target_changed(self) -> None:
        self._update_existing_channel_comparison()
        if self._candidates and len(self._decisions) == len(self._candidates):
            self._render_candidates()

    def _load_existing_channels_for_selected(self) -> list[Channel]:
        existing_hospital_id = str(self.match_target_combo.currentData() or "")
        if not existing_hospital_id or self.target_dir is None:
            return []
        db_path = self.target_dir / "data" / "app.db"
        if not db_path.is_file():
            return []
        repository = Repository(db_path)
        try:
            repository.initialize()
            return repository.list_channels(existing_hospital_id)
        finally:
            repository.close()

    def _update_existing_channel_comparison(self) -> ChannelSearchComparison:
        self._existing_channels = self._load_existing_channels_for_selected()
        comparison = compare_candidates_with_existing(self._candidates, self._existing_channels)
        self._candidate_is_existing = [item.is_existing for item in comparison.items]
        if self._existing_channels:
            summary = ", ".join(f"{channel.platform} ({channel.url})" for channel in self._existing_channels)
            self.existing_channels_label.setText(
                f"기존 확인 채널 {len(self._existing_channels)}개 유지됨: {summary} "
                "(조회 실패·미발견 시에도 삭제되지 않습니다.)"
            )
            self.existing_channels_label.setVisible(True)
        else:
            self.existing_channels_label.setText("")
            self.existing_channels_label.setVisible(False)
        return comparison

    def candidate_change_label(self, row: int) -> str:
        if 0 <= row < len(self._candidate_is_existing) and self._candidate_is_existing[row]:
            return "기존 채널"
        return "새 채널"

    def start_search(self) -> None:
        self._start_search()

    def _start_search(self) -> None:
        if self._is_searching or (self._worker_thread is not None and self._worker_thread.isRunning()):
            return
        hospital_name = self.hospital_name_edit.text().strip()
        if not hospital_name:
            self._set_status_badge("idle")
            self.status_label.setText("병원명을 입력해 주세요.")
            self.hospital_name_edit.setFocus()
            return
        if self.provider is None:
            self._set_status_badge("idle")
            self.status_label.setText(
                "공식 홈페이지·SNS 탐색은 구독 연동 Claude CLI에서만 지원합니다. "
                "AI 설정에서 Claude CLI를 선택하거나 병원 정보만 직접 등록할 수 있습니다."
            )
            return

        region = self.region_edit.text().strip() or None
        address = self.address_edit.text().strip() or None
        self._is_searching = True
        self.cancel_event.clear()
        self._set_controls_enabled(False)
        self.cancel_button.setEnabled(True)
        self._set_status_badge("searching")
        self.restrictions_label.setVisible(False)
        location_suffix = f" ({' · '.join(p for p in (region, address) if p)})" if (region or address) else ""
        searching_message = f"{hospital_name}{location_suffix}의 공식 홈페이지·SNS를 검색 중입니다…"
        self.status_label.setText(searching_message)
        self.search_progress_label.setText(searching_message)
        self.search_progress_label.setVisible(True)
        self.search_progress.setRange(0, 0)
        self.search_progress.setVisible(True)

        hospital_id = str(self.match_target_combo.currentData() or "") or "MANUAL-SEARCH"
        hospital = Hospital(hospital_id, hospital_name, region=region, address=address)
        self._worker_thread = QtCore.QThread(self)
        worker = _HospitalChannelSearchWorker(self.provider, hospital, self.cancel_event)
        self._worker = worker
        worker.moveToThread(self._worker_thread)
        self._worker_thread.started.connect(worker.run)
        worker.finished.connect(self._search_finished)
        worker.finished.connect(self._worker_thread.quit)
        worker.finished.connect(worker.deleteLater)
        self._worker_thread.finished.connect(self._cleanup_worker)
        self._worker_thread.start()

    def _set_controls_enabled(self, enabled: bool) -> None:
        self.search_button.setEnabled(enabled)
        self.hospital_name_edit.setEnabled(enabled)
        self.region_edit.setEnabled(enabled)
        self.address_edit.setEnabled(enabled)
        self.match_target_combo.setEnabled(enabled)
        self.register_button.setEnabled(enabled)

    def _cancel_search(self) -> None:
        self.cancel_event.set()
        self.cancel_button.setEnabled(False)
        self.search_progress_label.setText("검색을 취소하는 중입니다…")
        self.status_label.setText("현재 검색이 끝난 뒤 취소됩니다.")

    @QtCore.Slot(object)
    def _search_finished(self, result: ChannelSearchResult) -> None:
        self._is_searching = False
        self.search_progress.setVisible(False)
        self.search_progress_label.setVisible(False)
        self._search_result = result
        self._candidates = list(result.candidates)
        self._refresh_existing_matches(render_candidates=False)
        comparison = self._update_existing_channel_comparison()
        self._decisions = [
            DECISION_REGISTER
            if is_existing
            else (DECISION_PENDING if candidate.needs_confirmation else DECISION_REGISTER)
            for candidate, is_existing in zip(self._candidates, self._candidate_is_existing)
        ]
        self._render_candidates()
        self._set_controls_enabled(True)
        self.cancel_button.setEnabled(False)
        self._set_status_badge(result.status)

        if result.restrictions:
            details = ", ".join(f"{item.platform}({item.reason})" for item in result.restrictions)
            self.restrictions_label.setText(f"접근 제한 플랫폼: {details}")
            self.restrictions_label.setVisible(True)
        else:
            self.restrictions_label.setVisible(False)

        preserved_suffix = (
            f" 기존 확인 채널 {len(self._existing_channels)}개는 그대로 유지됩니다."
            if self._existing_channels
            else ""
        )
        if result.status == SEARCH_STATUS_CANCELLED:
            self.status_label.setText(f"{result.message or '검색을 취소했습니다.'}{preserved_suffix}")
        elif result.status == SEARCH_STATUS_FAILED:
            self.status_label.setText(
                f"검색 실패 · {result.message or '온라인 채널을 검색하지 못했습니다.'}{preserved_suffix}"
            )
        elif result.status == SEARCH_STATUS_ACCESS_RESTRICTED:
            detail = result.message or "로그인 필요 또는 접근 제한으로 공식 채널을 확인하지 못했습니다."
            self.status_label.setText(
                f"접근 제한 · {detail} 병원 정보만 먼저 등록하거나 링크를 직접 확인해 주세요.{preserved_suffix}"
            )
        elif result.status == SEARCH_STATUS_NOT_FOUND:
            self.status_label.setText(
                "미발견 · 확인할 수 있는 공식 홈페이지·SNS 후보를 찾지 못했습니다. "
                f"병원명·지역·주소를 확인하거나 병원만 먼저 등록할 수 있습니다.{preserved_suffix}"
            )
        elif result.status == SEARCH_STATUS_UNCERTAIN:
            diff_note = (
                f" (새 채널 {len(comparison.new_candidates)}개 · 기존 채널 {len(comparison.existing_candidates)}개)"
                if self._existing_channels
                else ""
            )
            self.status_label.setText(
                f"불확실 후보 {len(result.candidates)}개{diff_note}를 찾았습니다. "
                "링크와 근거를 확인해 '공식 채널로 등록'으로 확정하거나 '확인 필요 후보로 저장'으로 남기세요."
            )
        else:
            confident_count = len(result.confident_candidates)
            uncertain_count = len(result.uncertain_candidates)
            summary = f"후보 {len(result.candidates)}개(공식 확인 {confident_count}개"
            if uncertain_count:
                summary += f", 불확실·확인 필요 {uncertain_count}개"
            if self._existing_channels:
                summary += (
                    f" · 새 채널 {len(comparison.new_candidates)}개 · "
                    f"기존 채널 {len(comparison.existing_candidates)}개"
                )
            summary += ")를 찾았습니다. 링크와 근거를 확인한 뒤 등록 버튼을 눌러 저장하세요."
            if result.restrictions:
                summary += " 일부 플랫폼은 접근 제한으로 확인하지 못했습니다."
            self.status_label.setText(summary)

        if self._close_when_finished:
            self.accept()

    def _status_text_for_row(self, row: int) -> str:
        candidate = self._candidates[row]
        decision = self._decisions[row]
        is_existing = 0 <= row < len(self._candidate_is_existing) and self._candidate_is_existing[row]
        if is_existing:
            if decision == DECISION_EXCLUDE:
                return "기존 채널 유지 (추가 안 함)"
            return "기존 확인 채널"
        if decision == DECISION_EXCLUDE:
            return "제외"
        if candidate.needs_confirmation:
            if decision == DECISION_REGISTER:
                return "담당자 확인 완료"
            return "불확실 · 확인 필요"
        if decision == DECISION_PENDING:
            return "확인 필요 후보"
        return "공식 확인"

    def _on_decision_changed(self, row: int, combo: QtWidgets.QComboBox) -> None:
        if 0 <= row < len(self._decisions):
            self._decisions[row] = str(combo.currentData() or DECISION_EXCLUDE)
            status_item = self.table.item(row, 5)
            if status_item is not None:
                status_text = self._status_text_for_row(row)
                status_item.setText(status_text)
                self._style_status_item(status_item, self._candidates[row], self._decisions[row])

    @staticmethod
    def _style_status_item(item: QtWidgets.QTableWidgetItem, candidate: ChannelCandidate, decision: str) -> None:
        if decision == DECISION_EXCLUDE:
            item.setForeground(QtGui.QColor("#6b7280"))
        elif candidate.needs_confirmation and decision == DECISION_PENDING:
            item.setForeground(QtGui.QColor("#9a5b00"))
        elif decision == DECISION_REGISTER:
            item.setForeground(QtGui.QColor("#1e5e26"))
        else:
            item.setForeground(QtGui.QColor("#09223f"))

    def _render_candidates(self) -> None:
        self.table.setRowCount(len(self._candidates))
        for row, candidate in enumerate(self._candidates):
            decision = self._decisions[row]
            status_text = self._status_text_for_row(row)
            change_label = self.candidate_change_label(row)
            values = [
                candidate.platform,
                candidate.channel_name,
                candidate.url,
                candidate.evidence,
                f"{candidate.confidence:.0%}",
                status_text,
            ]
            for column, value in enumerate(values):
                item = QtWidgets.QTableWidgetItem(value)
                item.setFlags(item.flags() & ~QtCore.Qt.ItemFlag.ItemIsEditable)
                if column == 2:
                    item.setForeground(QtGui.QColor("#245c9e"))
                    item.setToolTip("더블 클릭하여 브라우저에서 열기")
                elif column == 5:
                    self._style_status_item(item, candidate, decision)
                self.table.setItem(row, column, item)

            combo = QtWidgets.QComboBox()
            for code, label in DECISION_OPTIONS:
                combo.addItem(label, code)
            initial_index = combo.findData(decision)
            if initial_index >= 0:
                combo.setCurrentIndex(initial_index)
            combo.currentIndexChanged.connect(
                lambda _idx, r=row, widget=combo: self._on_decision_changed(r, widget)
            )
            self.table.setCellWidget(row, 6, combo)

            change_item = QtWidgets.QTableWidgetItem(change_label)
            change_item.setFlags(change_item.flags() & ~QtCore.Qt.ItemFlag.ItemIsEditable)
            if change_label == "기존 채널":
                change_item.setForeground(QtGui.QColor("#4b5563"))
            else:
                change_item.setForeground(QtGui.QColor("#1e5e26"))
                font = change_item.font()
                font.setBold(True)
                change_item.setFont(font)
            self.table.setItem(row, 7, change_item)

    def _register_hospital(self) -> None:
        hospital_name = self.hospital_name_edit.text().strip()
        if not hospital_name:
            self.status_label.setText("병원명을 입력해 주세요.")
            self.hospital_name_edit.setFocus()
            return
        if self.target_dir is None:
            self.status_label.setText("먼저 메인 화면에서 Target · 결과 저장 폴더를 지정해 주세요.")
            return

        region = self.region_edit.text().strip() or None
        address = self.address_edit.text().strip() or None
        existing_hospital_id = str(self.match_target_combo.currentData() or "") or None
        confirmed = [
            candidate
            for candidate, decision in zip(self._candidates, self._decisions)
            if decision == DECISION_REGISTER
        ]
        pending = [
            candidate
            for candidate, decision in zip(self._candidates, self._decisions)
            if decision == DECISION_PENDING
        ]

        repository = Repository(self.target_dir / "data" / "app.db")
        try:
            repository.initialize()
            registration = register_hospital_with_channels(
                repository,
                hospital_name=hospital_name,
                region=region,
                address=address,
                existing_hospital_id=existing_hospital_id,
                force_new=existing_hospital_id is None,
                confirmed_channels=confirmed,
                pending_candidates=pending,
            )
            self._registration_result = registration
            output_warning = ""
            try:
                refresh_dashboard(repository, self.target_dir)
                generate_outputs(
                    repository,
                    self.target_dir,
                    MockProvider(),
                    reuse_summaries=True,
                )
            except OSError:
                output_warning = " (단, 결과물 갱신에 실패해 결과 저장 폴더와 권한을 확인해 주세요.)"
        except ValueError as exc:
            self.status_label.setText(str(exc))
            return
        finally:
            repository.close()

        action_label = "신규 등록" if registration.created else "기존 병원 업데이트"
        if registration.existing_channel_count > 0:
            channel_summary = (
                f"신규 채널 {registration.added_channel_count}개 · "
                f"기존 유지 {registration.existing_channel_count}개"
            )
        else:
            channel_summary = f"공식 채널 {registration.registered_channel_count}개"
        self.status_label.setText(
            f"{registration.hospital.hospital_name} {action_label} 완료 "
            f"(ID: {registration.hospital.hospital_id} · {channel_summary} · "
            f"확인 필요 후보 {registration.pending_candidate_count}개) · 대시보드·위키·엑셀을 갱신했습니다."
            f"{output_warning}"
        )
        self._refresh_existing_matches()

    def _open_link(self, row: int, column: int) -> None:
        item = self.table.item(row, column)
        if column == 2 and item is not None:
            QtGui.QDesktopServices.openUrl(QtCore.QUrl(item.text()))

    def _cleanup_worker(self) -> None:
        self._worker_thread = None
        self._worker = None

    def closeEvent(self, event) -> None:
        if self._worker_thread is not None and self._worker_thread.isRunning():
            self.cancel_event.set()
            self._close_when_finished = True
            event.ignore()
            return
        super().closeEvent(event)
