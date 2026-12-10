from __future__ import annotations

from threading import Event

from PySide6 import QtCore, QtGui, QtWidgets

from ..channel_discovery import ChannelCandidate, find_hospital_channels
from ..domain import Hospital
from ..providers import ProviderRequestError


class _HospitalChannelSearchWorker(QtCore.QObject):
    finished = QtCore.Signal(object, str)

    def __init__(self, provider: object, hospital: Hospital, cancel_event: Event):
        super().__init__()
        self.provider = provider
        self.hospital = hospital
        self.cancel_event = cancel_event

    @QtCore.Slot()
    def run(self) -> None:
        if self.cancel_event.is_set():
            self.finished.emit([], "검색을 취소했습니다.")
            return
        try:
            candidates = find_hospital_channels(self.provider, self.hospital)
        except ProviderRequestError as exc:
            self.finished.emit([], str(exc))
        except (OSError, TimeoutError):
            self.finished.emit([], "온라인 채널을 검색하지 못했습니다. 잠시 후 다시 시도해 주세요.")
        else:
            self.finished.emit(candidates, "")


class HospitalChannelSearchDialog(QtWidgets.QDialog):
    """Search public hospital channels for a user-entered hospital name.

    Search results stay in the dialog as review-only candidates. A hospital is
    not inserted into the imported-hospital database just because somebody
    searched for its name.
    """

    def __init__(self, provider: object, hospital_name: str, *, parent=None):
        super().__init__(parent)
        self.provider = provider
        self.cancel_event = Event()
        self._worker_thread: QtCore.QThread | None = None
        self._close_when_finished = False
        self._candidates: list[ChannelCandidate] = []
        self.setWindowTitle("공식 홈페이지·SNS 탐색")
        self.resize(980, 520)

        layout = QtWidgets.QVBoxLayout(self)
        intro = QtWidgets.QLabel(
            "병원명을 기준으로 공식 홈페이지와 공개 SNS 후보를 찾습니다. "
            "검색 결과는 확인용이며 자동으로 병원 데이터에 등록하지 않습니다."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        search_row = QtWidgets.QHBoxLayout()
        name_label = QtWidgets.QLabel("병원명")
        self.hospital_name_edit = QtWidgets.QLineEdit(hospital_name)
        self.hospital_name_edit.setObjectName("hospital_name_edit")
        self.hospital_name_edit.setAccessibleName("탐색할 병원명")
        self.hospital_name_edit.setPlaceholderText("예: 목업 병원")
        self.search_button = QtWidgets.QPushButton("탐색")
        self.search_button.setObjectName("hospital_channel_search_button")
        self.search_button.clicked.connect(self._start_search)
        search_row.addWidget(name_label)
        search_row.addWidget(self.hospital_name_edit, 1)
        search_row.addWidget(self.search_button)
        layout.addLayout(search_row)

        control_row = QtWidgets.QHBoxLayout()
        self.status_label = QtWidgets.QLabel("검색을 시작하면 후보 링크와 근거를 보여 줍니다.")
        self.status_label.setWordWrap(True)
        control_row.addWidget(self.status_label, 1)
        self.cancel_button = QtWidgets.QPushButton("취소")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel_search)
        control_row.addWidget(self.cancel_button)
        layout.addLayout(control_row)

        self.table = QtWidgets.QTableWidget(0, 5)
        self.table.setObjectName("hospital_channel_candidates_table")
        self.table.setHorizontalHeaderLabels(["채널", "이름", "링크", "근거", "확신도"])
        self.table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.table.cellDoubleClicked.connect(self._open_link)
        layout.addWidget(self.table)

    @property
    def candidates(self) -> tuple[ChannelCandidate, ...]:
        return tuple(self._candidates)

    def start_search(self) -> None:
        self._start_search()

    def _start_search(self) -> None:
        if self._worker_thread is not None and self._worker_thread.isRunning():
            return
        hospital_name = self.hospital_name_edit.text().strip()
        if not hospital_name:
            self.status_label.setText("병원명을 입력해 주세요.")
            self.hospital_name_edit.setFocus()
            return

        self.cancel_event.clear()
        self.search_button.setEnabled(False)
        self.hospital_name_edit.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.status_label.setText(f"{hospital_name}의 공식 홈페이지·SNS를 검색 중입니다…")
        hospital = Hospital("MANUAL-SEARCH", hospital_name)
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

    def _cancel_search(self) -> None:
        self.cancel_event.set()
        self.cancel_button.setEnabled(False)
        self.status_label.setText("현재 검색이 끝난 뒤 취소됩니다.")

    @QtCore.Slot(object, str)
    def _search_finished(self, candidates: list[ChannelCandidate], error: str) -> None:
        self._candidates = list(candidates)
        self._render_candidates()
        self.search_button.setEnabled(True)
        self.hospital_name_edit.setEnabled(True)
        self.cancel_button.setEnabled(False)
        if error:
            self.status_label.setText(error)
        elif candidates:
            self.status_label.setText(
                f"후보 {len(candidates)}개를 찾았습니다. 링크와 근거를 확인해 주세요."
            )
        else:
            self.status_label.setText("확인할 수 있는 공식 홈페이지·SNS 후보를 찾지 못했습니다.")
        if self._close_when_finished:
            self.accept()

    def _render_candidates(self) -> None:
        self.table.setRowCount(len(self._candidates))
        for row, candidate in enumerate(self._candidates):
            values = [
                candidate.platform,
                candidate.channel_name,
                candidate.url,
                candidate.evidence,
                f"{candidate.confidence:.0%}",
            ]
            for column, value in enumerate(values):
                item = QtWidgets.QTableWidgetItem(value)
                if column == 2:
                    item.setForeground(QtGui.QColor("#245c9e"))
                    item.setToolTip("더블 클릭하여 브라우저에서 열기")
                self.table.setItem(row, column, item)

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
