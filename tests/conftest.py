"""Shared test fixtures: a fake Plex server and isolated file locations."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.config import Config  # noqa: E402
from core.providers import MovieContext  # noqa: E402


class FakePlex:
    """In-memory stand-in for PlexClient that records every write."""

    def __init__(self, movies: dict[str, dict] | None = None, sections=None):
        # ratingKey -> movie dict (title, editionTitle, Media, Field, ...)
        self.movies = movies or {}
        self.sections = sections or [{"key": "1", "title": "Movies", "type": "movie"}]
        self.writes: list[tuple[str, str]] = []
        self.fail_writes = False
        self.fail_sections = False

    # reads
    def movie_sections(self):
        return self.sections

    def section_movies(self, key):
        if self.fail_sections:
            raise RuntimeError("library unavailable")
        return [dict(m, ratingKey=k) for k, m in self.movies.items()]

    def metadata(self, key):
        m = self.movies.get(str(key))
        return dict(m, ratingKey=str(key)) if m else None

    def metadata_batch(self, keys, batch_size=50):
        return {str(k): self.metadata(k) for k in keys if self.metadata(k)}

    def extras(self, key):
        return []

    # writes
    def _write(self, key, title):
        if self.fail_writes:
            raise RuntimeError("write failed")
        self.writes.append((str(key), title))
        self.movies[str(key)]["editionTitle"] = title

    def set_edition(self, key, title, previous=None):
        self._write(key, title)

    def clear_edition(self, key):
        self._write(key, "")

    def restore_edition(self, key, title):
        self._write(key, title)


def movie(title="Movie", year=2010, file="Movie.2010.1080p.BluRay.mkv", edition="", **extra) -> dict:
    return {
        "title": title, "year": year, "editionTitle": edition,
        "Media": [{"videoResolution": "1080", "Part": [{"file": f"/movies/{file}", "size": 10, "Stream": []}]}],
        **extra,
    }


def ctx(file_name="x.mkv", cfg: Config | None = None, **movie_fields) -> MovieContext:
    return MovieContext(movie=movie_fields, file_name=file_name, config=cfg or Config(), plex=None)


@pytest.fixture
def fake_plex():
    return FakePlex


@pytest.fixture
def isolated_paths(tmp_path, monkeypatch):
    """Point every file the app writes at a temp directory."""
    from core import backups, history, paths
    from core.providers import rating

    monkeypatch.setattr(paths, "CONFIG_FILE", tmp_path / "config.ini")
    monkeypatch.setattr(backups, "BACKUP_DIR", tmp_path / "backup")
    monkeypatch.setattr(backups, "UNDO_SNAPSHOT_FILE", tmp_path / "backup" / ".undo.json")
    monkeypatch.setattr(history, "HISTORY_FILE", tmp_path / "logs" / "run_history.jsonl")
    monkeypatch.setattr(rating, "_cache", rating.RatingCache(tmp_path / "cache" / "lb.json"))
    return tmp_path
