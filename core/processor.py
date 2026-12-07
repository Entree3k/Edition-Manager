"""Movie processing: apply or reset edition titles across the library."""

from __future__ import annotations

import logging
import os
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

from .config import Config
from .editions import format_title, run_providers
from .plex import PlexClient, edition_locked
from .progress import Progress
from .providers import MovieContext

logger = logging.getLogger(__name__)

# Outcomes of processing one movie (keys of the counts recorded in run history).
UPDATED = "updated"      # edition title written
CLEARED = "cleared"      # existing title removed because no module matched
UNCHANGED = "unchanged"  # title already correct: no write sent to Plex
NO_FILE = "no_file"      # no media file to inspect
FAILED = "failed"        # an error stopped this movie


class RunCounts:
    """Thread-safe tally of per-movie outcomes."""

    def __init__(self):
        self._counts = Counter()
        self._lock = threading.Lock()

    def add(self, outcome: str) -> None:
        with self._lock:
            self._counts[outcome] += 1

    def as_dict(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)


def _collect_movies(plex: PlexClient, skip_libraries: set[str]) -> list[dict]:
    movies = []
    for section in plex.movie_sections():
        title = section.get("title")
        if title in skip_libraries:
            continue
        section_movies = plex.section_movies(section["key"])
        logger.info(f"Library: {title}, Movies: {len(section_movies)}")
        movies.extend(section_movies)
    return movies


def _main_file_name(movie: dict) -> str | None:
    """Basename of the largest media part — the file detectors should look at."""
    parts = [part for media in movie.get("Media", []) for part in media.get("Part", [])]
    if not parts:
        return None
    largest = max(parts, key=lambda p: p.get("size") or 0)
    return os.path.basename(largest.get("file") or "") or None


def _is_unchanged(movie: dict, new_title: str) -> bool:
    """True when Plex already shows exactly this edition title, so no write is needed.

    A matching non-empty title is rewritten only when Plex positively reports the
    field as unlocked, so the lock that protects it from agent refreshes gets set.
    """
    current = movie.get("editionTitle") or ""
    if current != new_title:
        return False
    if new_title and edition_locked(movie) is False:
        return False
    return True


def process_single(cfg: Config, plex: PlexClient, movie: dict,
                   prefetched: dict[str, dict] | None = None) -> str:
    """Build and write the edition title for one movie. Returns the outcome."""
    rating_key = str(movie["ratingKey"])

    detailed = (prefetched or {}).get(rating_key)
    if detailed is None:
        try:
            detailed = plex.metadata(rating_key)
        except Exception as err:
            logger.warning(f"Could not fetch metadata for {movie.get('title', 'Unknown')}: {err}")
    movie_data = detailed or movie

    file_name = _main_file_name(movie_data)
    if not file_name:
        logger.info(f"{movie_data.get('title', 'Unknown')}: skipped (no media file found)")
        return NO_FILE

    ctx = MovieContext(movie=movie_data, file_name=file_name, config=cfg, plex=plex)
    results = run_providers(ctx)
    title = movie_data.get("title", "Unknown")

    edition = format_title(results, cfg) if results else ""
    if _is_unchanged(movie_data, edition):
        logger.debug(f"{title}: unchanged")
        return UNCHANGED

    plex.set_edition(rating_key, edition, previous=movie_data.get("editionTitle") or None)
    if edition:
        logger.info(f"{title}: {edition}")
        return UPDATED
    logger.info(f"{title}: Cleared edition information")
    return CLEARED


def _log_summary(counts: dict[str, int]) -> None:
    logger.info(
        "Summary: "
        f"{counts.get(UPDATED, 0)} updated, {counts.get(UNCHANGED, 0)} unchanged, "
        f"{counts.get(CLEARED, 0)} cleared, {counts.get(NO_FILE, 0)} without a file, "
        f"{counts.get(FAILED, 0)} failed"
    )


def process_all(cfg: Config, plex: PlexClient) -> dict[str, int]:
    movies = _collect_movies(plex, cfg.skip_libraries)
    logger.info(f"Total movies found: {len(movies)}")

    counts = RunCounts()
    progress = Progress()
    progress.set_total(len(movies))
    total_batches = (len(movies) + cfg.batch_size - 1) // cfg.batch_size

    with ThreadPoolExecutor(max_workers=cfg.max_workers) as executor:
        for i in range(0, len(movies), cfg.batch_size):
            batch = movies[i:i + cfg.batch_size]
            batch_num = i // cfg.batch_size + 1

            keys = [str(m["ratingKey"]) for m in batch]
            logger.info(f"Batch {batch_num}/{total_batches}: prefetching metadata for {len(keys)} movies...")
            prefetched = plex.metadata_batch(keys, cfg.metadata_batch_size)

            futures = [
                executor.submit(_process_safely, cfg, plex, movie, prefetched, counts)
                for movie in batch
            ]
            for _ in as_completed(futures):
                progress.step()
            logger.info(f"Batch {batch_num}/{total_batches}: complete")

    result = counts.as_dict()
    _log_summary(result)
    return result


def _process_safely(cfg, plex, movie, prefetched, counts: RunCounts) -> None:
    try:
        counts.add(process_single(cfg, plex, movie, prefetched))
    except Exception as err:
        counts.add(FAILED)
        logger.error(f"Error processing {movie.get('title', 'Unknown')}: {err}")


def process_one(cfg: Config, plex: PlexClient, rating_key) -> dict[str, int] | None:
    """Process a single movie. Returns its counts, or None if the movie was not found."""
    movie = plex.metadata(rating_key)
    if not movie:
        logger.error(f"Movie with ratingKey {rating_key} not found.")
        return None

    logger.info(f"Processing ratingKey={rating_key} ...")
    progress = Progress()
    progress.set_total(1)
    counts = RunCounts()
    _process_safely(cfg, plex, movie, {str(movie["ratingKey"]): movie}, counts)
    progress.step()
    result = counts.as_dict()
    if result.get(UNCHANGED):
        logger.info(f"{movie.get('title', 'Unknown')}: edition title already up to date")
    return result


def reset_all(cfg: Config, plex: PlexClient) -> dict[str, int]:
    movies = [m for m in _collect_movies(plex, cfg.skip_libraries) if m.get("editionTitle")]
    logger.info(f"Total movies to reset: {len(movies)}")

    counts = RunCounts()
    progress = Progress()
    progress.set_total(len(movies))

    def _reset_one(movie):
        try:
            plex.clear_edition(movie["ratingKey"])
            counts.add(CLEARED)
            logger.info(f"Reset: {movie.get('title', 'Unknown')}")
        except Exception as err:
            counts.add(FAILED)
            logger.error(f"Error resetting {movie.get('title', 'Unknown')}: {err}")

    with ThreadPoolExecutor(max_workers=cfg.max_workers) as executor:
        futures = [executor.submit(_reset_one, m) for m in movies]
        for _ in as_completed(futures):
            progress.step()
    result = counts.as_dict()
    logger.info(f"Summary: {result.get(CLEARED, 0)} reset, {result.get(FAILED, 0)} failed")
    return result
