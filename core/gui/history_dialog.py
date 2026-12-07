"""Run history dialog: a table of past operations read from logs/run_history.jsonl."""

from __future__ import annotations

from datetime import datetime

from PySide6 import QtCore, QtGui, QtWidgets

from .. import history
from ..paths import LOG_DIR
from . import theme

_OPERATIONS = {
    "all": "Process all movies",
    "one": "Process one movie",
    "reset": "Reset all movies",
    "backup": "Backup",
    "restore": "Restore",
    "undo": "Undo last run",
    "webhook": "New movie (webhook)",
}
_TRIGGERS = {"gui": "You", "scheduler": "Schedule", "webhook": "Webhook", "cli": "Command line"}
_STATUS = {"success": "Success", "errors": "Finished with errors", "failed": "Failed", "cancelled": "Cancelled"}
_COUNT_ORDER = ["updated", "restored", "cleared", "unchanged", "no_file", "missing", "invalid", "failed"]
_COUNT_LABELS = {"no_file": "without a file", "missing": "no longer in Plex"}


def _when(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).strftime("%b %d, %Y  %I:%M %p").replace("  0", "  ")
    except (TypeError, ValueError):
        return iso or ""


def _duration(seconds) -> str:
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return ""
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes}m {secs:02d}s" if minutes < 60 else f"{minutes // 60}h {minutes % 60:02d}m"


def _results(counts: dict) -> str:
    parts = []
    for key in _COUNT_ORDER + sorted(k for k in counts if k not in _COUNT_ORDER):
        value = counts.get(key)
        if isinstance(value, int) and value > 0:
            parts.append(f"{value:,} {_COUNT_LABELS.get(key, key.replace('_', ' '))}")
    return " · ".join(parts)


class HistoryDialog(QtWidgets.QDialog):
    COLUMNS = ["When", "Operation", "Started by", "Result", "Movies", "Duration", "Details"]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Run History")
        self.resize(1040, 560)
        self.setMinimumSize(720, 400)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 18)
        layout.setSpacing(12)
        title = QtWidgets.QLabel("Run history")
        title.setObjectName("PageTitle")
        layout.addWidget(title)
        hint = QtWidgets.QLabel(
            "Every operation is recorded here, including scheduled runs and movies tagged by the webhook. "
            "Full details are in the log files.")
        hint.setObjectName("Hint")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.table = QtWidgets.QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        header.setStretchLastSection(True)
        layout.addWidget(self.table, 1)

        self.empty_label = QtWidgets.QLabel("No runs recorded yet. Process your library or create a backup to start.")
        self.empty_label.setObjectName("Hint")
        layout.addWidget(self.empty_label)

        buttons = QtWidgets.QHBoxLayout()
        btn_logs = QtWidgets.QPushButton("Open Log Folder")
        btn_logs.setObjectName("Outlined")
        btn_logs.clicked.connect(self._open_logs)
        btn_refresh = QtWidgets.QPushButton("Refresh")
        btn_refresh.setObjectName("Outlined")
        btn_refresh.clicked.connect(self.refresh)
        btn_close = QtWidgets.QPushButton("Close")
        btn_close.setObjectName("Primary")
        btn_close.clicked.connect(self.accept)
        buttons.addWidget(btn_logs)
        buttons.addWidget(btn_refresh)
        buttons.addStretch(1)
        buttons.addWidget(btn_close)
        layout.addLayout(buttons)

        self.refresh()

    def refresh(self) -> None:
        entries = history.read(limit=500)
        t = theme.current
        colors = {"success": t.success, "errors": t.warning, "failed": t.danger, "cancelled": t.subtext}
        self.table.setRowCount(len(entries))
        for row, entry in enumerate(entries):
            status = entry.get("status", "")
            counts = entry.get("counts") or {}
            detail = entry.get("detail") or counts.get("backup_file", "")
            values = [
                _when(entry.get("started_at", "")),
                _OPERATIONS.get(entry.get("operation"), entry.get("operation", "")),
                _TRIGGERS.get(entry.get("trigger"), entry.get("trigger", "")),
                _STATUS.get(status, status),
                _results(counts),
                _duration(entry.get("duration_s")),
                str(detail),
            ]
            for col, value in enumerate(values):
                item = QtWidgets.QTableWidgetItem(value)
                item.setToolTip(value)
                if col == 3 and status in colors:
                    item.setForeground(QtGui.QColor(colors[status]))
                self.table.setItem(row, col, item)
        self.empty_label.setVisible(not entries)

    def _open_logs(self) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(LOG_DIR)))
