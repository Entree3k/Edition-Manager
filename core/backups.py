"""Backups and the undo snapshot.

Manual backups are timestamped JSON files (the newest few are kept).
The undo snapshot is a single hidden file overwritten before each bulk
operation so the last Process All / Reset All can be reverted.
"""

from __future__ import annotations

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from .paths import BACKUP_DIR, UNDO_SNAPSHOT_FILE
from .plex import PlexClient, validate_rating_key
from .progress import Progress

logger = logging.getLogger(__name__)

KEEP_BACKUPS = 4
RESTORE_WORKERS = 8


def list_backups() -> list[Path]:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    return sorted(BACKUP_DIR.glob("metadata_backup_*.json"))


def latest_backup() -> Path | None:
    files = list_backups()
    return files[-1] if files else None


def _snapshot_editions(plex: PlexClient, strict: bool = False) -> dict[str, dict]:
    """Capture {ratingKey: {title, editionTitle}} for every movie on the server.

    With strict=True a library that cannot be read raises instead of being
    skipped, so callers that rely on a complete picture (undo, restore) never
    act on a partial one.
    """
    data = {}
    for section in plex.movie_sections():
        try:
            for movie in plex.section_movies(section["key"]):
                data[str(movie["ratingKey"])] = {
                    "title": movie.get("title", ""),
                    "editionTitle": movie.get("editionTitle", ""),
                }
        except Exception as err:
            if strict:
                raise RuntimeError(f"could not read library {section.get('title', '?')}: {err}") from err
            logger.warning(f"Error fetching library {section.get('title', '?')}: {err}")
    return data


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    tmp.replace(path)


def backup_metadata(plex: PlexClient, backup_file: Path | None = None) -> Path:
    payload = {
        "version": "1.0",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "data": _snapshot_editions(plex),
    }
    if backup_file is None:
        ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        backup_file = BACKUP_DIR / f"metadata_backup_{ts}.json"

    _write_json_atomic(backup_file, payload)
    logger.info(f"Backup complete. {len(payload['data'])} movies saved to {backup_file}")
    prune_old_backups()
    return backup_file


def prune_old_backups(keep: int = KEEP_BACKUPS) -> None:
    files = list_backups()
    for path in files[:-keep] if len(files) > keep else []:
        try:
            path.unlink()
        except Exception as err:
            logger.warning(f"Could not delete old backup '{path}': {err}")


def _restore_editions(plex: PlexClient, data: dict) -> dict[str, int]:
    """Write back edition titles from a snapshot, skipping movies already correct.

    Returns counts: restored, unchanged, missing (no longer on the server),
    invalid (malformed entries) and failed.
    """
    counts = {"restored": 0, "unchanged": 0, "missing": 0, "invalid": 0, "failed": 0}
    current = _snapshot_editions(plex, strict=True)

    to_write = []
    for rating_key, meta in data.items():
        try:
            key = validate_rating_key(rating_key)
            desired = meta.get("editionTitle", "") or "" if isinstance(meta, dict) else None
            if not isinstance(desired, str):
                raise ValueError("editionTitle is not text")
        except ValueError as err:
            counts["invalid"] += 1
            logger.warning(f"Skipping invalid backup entry {str(rating_key)[:40]!r}: {err}")
            continue
        if key not in current:
            counts["missing"] += 1
        elif (current[key].get("editionTitle") or "") == desired:
            counts["unchanged"] += 1
        else:
            to_write.append((key, desired, current[key].get("title", "")))

    logger.info(f"{len(to_write)} movies need restoring; {counts['unchanged']} already match the backup.")
    progress = Progress()
    progress.set_total(len(to_write))
    lock = threading.Lock()

    def _restore_one(item):
        rating_key, edition, title = item
        try:
            plex.restore_edition(rating_key, edition)
            outcome = "restored"
            logger.info(f"Restored: {title or rating_key} -> {edition or '(no edition)'}")
        except Exception as err:
            outcome = "failed"
            logger.error(f"Failed restore id={rating_key}: {err}")
        with lock:
            counts[outcome] += 1
        progress.step()

    with ThreadPoolExecutor(max_workers=RESTORE_WORKERS) as executor:
        futures = [executor.submit(_restore_one, item) for item in to_write]
        for _ in as_completed(futures):
            pass

    logger.info(
        f"Summary: {counts['restored']} restored, {counts['unchanged']} unchanged, "
        f"{counts['missing']} no longer in Plex, {counts['invalid']} invalid, {counts['failed']} failed"
    )
    return counts


def _load_backup_data(path: Path) -> dict | None:
    """Read a backup/snapshot file; returns its {ratingKey: meta} mapping or None if unusable."""
    try:
        with path.open("r", encoding="utf-8") as f:
            payload = json.load(f)
    except (OSError, ValueError) as err:
        logger.error(f"Could not read {path.name}: {err}")
        return None
    data = payload.get("data", payload) if isinstance(payload, dict) else None  # tolerate pre-1.0 format
    if not isinstance(data, dict):
        logger.error(f"{path.name} is not an Edition Manager backup file.")
        return None
    return data


def restore_metadata(plex: PlexClient, backup_file: Path | str | None = None) -> dict[str, int] | None:
    """Restore edition titles from a backup. Returns counts, or None if nothing could be restored."""
    if backup_file is None:
        backup_file = latest_backup()
        if not backup_file:
            logger.error("No backup files found.")
            return None
        logger.info(f"Using latest backup: {backup_file}")

    backup_file = Path(backup_file)
    if not backup_file.exists():
        logger.error(f"Backup file not found: {backup_file}")
        return None

    data = _load_backup_data(backup_file)
    if data is None:
        return None

    logger.info(f"Starting restore from {backup_file} for {len(data)} movies")
    counts = _restore_editions(plex, data)
    logger.info("Restore complete.")
    return counts


# ---- Undo snapshot -----------------------------------------------------------

def create_undo_snapshot(plex: PlexClient) -> Path | None:
    """Save every movie's current edition title. Returns None if the snapshot is incomplete."""
    try:
        data = _snapshot_editions(plex, strict=True)
    except Exception as err:
        logger.error(f"Could not create undo snapshot: {err}")
        return None

    payload = {
        "version": "1.0",
        "type": "undo_snapshot",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "data": data,
    }
    try:
        _write_json_atomic(UNDO_SNAPSHOT_FILE, payload)
    except Exception as err:
        logger.error(f"Could not write undo snapshot: {err}")
        return None
    logger.info(f"Undo snapshot created with {len(data)} movies.")
    return UNDO_SNAPSHOT_FILE


def restore_undo_snapshot(plex: PlexClient) -> dict[str, int] | None:
    """Revert to the undo snapshot. Returns counts, or None if there is nothing usable to undo."""
    if not UNDO_SNAPSHOT_FILE.exists():
        logger.error("No undo snapshot available.")
        return None

    data = _load_backup_data(UNDO_SNAPSHOT_FILE)
    if data is None:
        return None
    if not data:
        logger.error("Undo snapshot is empty.")
        return None

    logger.info(f"Restoring from undo snapshot ({len(data)} movies)...")
    counts = _restore_editions(plex, data)
    logger.info("Undo restore complete.")
    return counts
