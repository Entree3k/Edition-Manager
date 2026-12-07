"""Run history: one JSON line per operation in logs/run_history.jsonl.

Every CLI operation (and every webhook-triggered movie) appends a record with
what ran, what triggered it, how it ended, and the per-movie counts. The GUI
reads these back for its History dialog.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime
from pathlib import Path

from .paths import HISTORY_FILE

logger = logging.getLogger(__name__)

TRIGGER_ENV = "EDITION_MANAGER_TRIGGER"  # set by the GUI: "gui" or "scheduler"
MAX_BYTES = 1024 * 1024                   # trim once the file passes ~1 MB...
KEEP_RECORDS = 500                        # ...down to the newest 500 records

_lock = threading.Lock()


def current_trigger(default: str = "cli") -> str:
    return os.environ.get(TRIGGER_ENV, "").strip() or default


def record(operation: str, trigger: str, status: str, started: datetime,
           finished: datetime | None = None, counts: dict | None = None,
           detail: str = "", path: Path | None = None) -> None:
    """Append one run record. Never raises: history must not break an operation."""
    path = path or HISTORY_FILE
    finished = finished or datetime.now()
    entry = {
        "started_at": started.isoformat(timespec="seconds"),
        "finished_at": finished.isoformat(timespec="seconds"),
        "duration_s": round((finished - started).total_seconds(), 1),
        "operation": operation,
        "trigger": trigger,
        "status": status,
        "counts": counts or {},
        "detail": detail,
    }
    try:
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            if path.stat().st_size > MAX_BYTES:
                _trim(path)
    except OSError as err:
        logger.warning(f"Could not write run history: {err}")


def _trim(path: Path) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()[-KEEP_RECORDS:]
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(path)


def read(limit: int = 200, path: Path | None = None) -> list[dict]:
    """Newest-first list of run records (malformed lines are skipped)."""
    path = path or HISTORY_FILE
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    entries = []
    for line in reversed(lines):
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
        if len(entries) >= limit:
            break
    return entries
