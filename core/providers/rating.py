"""Rating detector: TMDb score, Rotten Tomatoes percentage, or Letterboxd stars."""

from __future__ import annotations

import atexit
import json
import logging
import re
import threading
import time
from pathlib import Path
from urllib.parse import quote

from .. import net
from ..paths import LETTERBOXD_CACHE_FILE
from . import MovieContext, provider

logger = logging.getLogger(__name__)

_BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


@provider("Rating", "rating")
def rating(ctx: MovieContext) -> str | None:
    source = ctx.config.rating_source
    if source == "rotten_tomatoes":
        return _rotten_tomatoes(ctx.movie, ctx.config.rotten_tomatoes_type)
    if source == "letterboxd":
        return _letterboxd(ctx.movie, ctx.config.letterboxd_cache_days)
    # "imdb" (historical name) — actually TMDb vote_average on a 0-10 scale.
    return _tmdb(ctx.movie, ctx.config.tmdb_api_key)


# ---- TMDb ------------------------------------------------------------------

def _tmdb(movie: dict, api_key: str) -> str | None:
    if not api_key:
        logger.error("TMDb API key is missing.")
        return None
    title, year = movie.get("title"), movie.get("year")
    if not title or not year:
        return None
    try:
        resp = net.request(
            "GET", "https://api.themoviedb.org/3/search/movie",
            params={"api_key": api_key, "query": title, "year": year},
            timeout=10,
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])
        if results:
            score = results[0].get("vote_average")
            if score is not None:
                return f"{float(score):.1f}"
    except Exception as err:
        logger.error(f"Error fetching TMDb rating for {title} ({year}): {err}")
    return None


# ---- Rotten Tomatoes (from Plex's own rating fields) -------------------------

def _format_percent(value) -> str | None:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    # Plex may report 0-10 (8.4) or 0-100 style values.
    pct = int(round(num * 10)) if num <= 10 else int(round(num))
    return f"{pct}%"


def _rotten_tomatoes(movie: dict, rt_type: str) -> str | None:
    critic = _format_percent(movie.get("rating"))
    audience = _format_percent(movie.get("audienceRating"))
    if rt_type == "audience":
        return audience or critic
    return critic or audience


# ---- Letterboxd (scraped, cached on disk) -------------------------------------

DAY = 86_400
MISS_TTL = DAY            # films not found are retried after a day
SAVE_EVERY = 20           # write the cache file after this many new lookups
PRUNE_AFTER = 90 * DAY    # drop entries not refreshed for this long


class RatingCache:
    """Letterboxd ratings persisted to cache/letterboxd_ratings.json.

    A rating is reused for `cache_days` days, then fetched again so it stays
    accurate as new reviews come in. If a refresh fails (network error,
    Letterboxd unavailable) the last known rating is kept and retried next run.
    """

    def __init__(self, path: Path = LETTERBOXD_CACHE_FILE):
        self.path = path
        self._entries: dict[str, dict] | None = None  # key -> {"value", "fetched"}
        self._dirty = 0
        self._lock = threading.Lock()

    def _load(self) -> dict[str, dict]:
        if self._entries is None:
            self._entries = self._read_file()
        return self._entries

    def _read_file(self) -> dict[str, dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        entries = data.get("entries", {}) if isinstance(data, dict) else {}
        if not isinstance(entries, dict):
            return {}
        return {k: v for k, v in entries.items()
                if isinstance(v, dict) and isinstance(v.get("fetched"), (int, float))}

    def lookup(self, key: str, cache_days: int) -> tuple[bool, str | None]:
        """Return (fresh, value). fresh=False means the caller should fetch again;
        value may still hold the last known rating to fall back on."""
        with self._lock:
            entry = self._load().get(key)
        if entry is None:
            return False, None
        value = entry.get("value")
        ttl = cache_days * DAY if value is not None else min(MISS_TTL, cache_days * DAY)
        return time.time() - entry["fetched"] < ttl, value

    def store(self, key: str, value: str | None) -> None:
        with self._lock:
            self._load()[key] = {"value": value, "fetched": time.time()}
            self._dirty += 1
            should_save = self._dirty >= SAVE_EVERY
        if should_save:
            self.save()

    def save(self) -> None:
        """Merge with the file on disk (another process may have written it) and save atomically."""
        with self._lock:
            if not self._dirty or self._entries is None:
                return
            merged = self._read_file()
            for key, entry in self._entries.items():
                if key not in merged or entry["fetched"] >= merged[key]["fetched"]:
                    merged[key] = entry
            cutoff = time.time() - PRUNE_AFTER
            merged = {k: v for k, v in merged.items() if v["fetched"] >= cutoff}
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"version": 1, "entries": merged}, ensure_ascii=False),
                               encoding="utf-8")
                tmp.replace(self.path)
                self._entries = merged
                self._dirty = 0
            except OSError as err:
                logger.warning(f"Could not save Letterboxd rating cache: {err}")

    def clear(self) -> None:
        with self._lock:
            self._entries = {}
            self._dirty = 0
            try:
                self.path.unlink(missing_ok=True)
            except OSError as err:
                logger.warning(f"Could not delete Letterboxd rating cache: {err}")

    def size(self) -> int:
        return len(self._read_file())


_cache = RatingCache()
atexit.register(_cache.save)


def clear_letterboxd_cache() -> None:
    _cache.clear()


def letterboxd_cache_size() -> int:
    return _cache.size()


def _title_to_slug(title: str) -> str:
    slug = re.sub(r"[^\w\s-]", "", title.lower())
    slug = re.sub(r"[\s_]+", "-", slug)
    slug = re.sub(r"-+", "-", slug)
    return slug.strip("-")


_LB_RATING_PATTERNS = [
    re.compile(r'"ratingValue"\s*:\s*([\d.]+)', re.IGNORECASE),  # JSON-LD, most reliable
    re.compile(r'<meta\s+name="twitter:data2"\s+content="([\d.]+)\s+out\s+of\s+5"', re.IGNORECASE),
    re.compile(r'class="average-rating"[^>]*>\s*<a[^>]*>([\d.]+)</a>', re.IGNORECASE),
]
# The page title carries the release year: <meta property="og:title" content="Dune (2021)" />
_LB_YEAR_PATTERN = re.compile(r'<meta\s+property="og:title"\s+content="[^"]*\((\d{4})\)"', re.IGNORECASE)


def _year_matches(page: str, year) -> bool:
    """False only when the page clearly belongs to a different film (year off by more than 1)."""
    if not year:
        return True
    match = _LB_YEAR_PATTERN.search(page)
    if not match:
        return True
    try:
        return abs(int(match.group(1)) - int(year)) <= 1
    except ValueError:
        return True


def _lb_rating_from_url(url: str, year=None) -> str | None:
    try:
        resp = net.request("GET", url, headers=_BROWSER_HEADERS, timeout=10, attempts=3)
        if resp.status_code != 200:
            return None
        if not _year_matches(resp.text, year):
            return None  # e.g. /film/dune/ is the 1984 film, not Dune (2021)
        for pattern in _LB_RATING_PATTERNS:
            match = pattern.search(resp.text)
            if match:
                value = float(match.group(1))
                if 0 < value <= 5:
                    return f"{value:.1f}/5"
    except Exception:
        pass
    return None


def _lb_search_slug(title: str, year) -> str | None:
    """Fallback search when the locally-built slug doesn't match a film page."""
    query = f"{title} {year}" if year else title
    try:
        resp = net.request(
            "GET", f"https://letterboxd.com/search/films/{quote(query, safe='')}/",
            headers=_BROWSER_HEADERS, timeout=10, attempts=3,
        )
        if resp.status_code == 200:
            match = re.search(r'data-film-slug="([^"]+)"', resp.text)
            if match:
                return match.group(1)
    except Exception:
        pass
    return None


def _fetch_letterboxd(title: str, year) -> str | None:
    slug = _title_to_slug(title)
    urls = []
    if year:  # year-suffixed slug first: it pins the right film when a title was remade
        urls.append(f"https://letterboxd.com/film/{slug}-{year}/")
    urls.append(f"https://letterboxd.com/film/{slug}/")
    for url in urls:
        result = _lb_rating_from_url(url, year)
        if result:
            return result

    search_slug = _lb_search_slug(title, year)
    if search_slug:
        return _lb_rating_from_url(f"https://letterboxd.com/film/{search_slug}/", year)
    return None


def _letterboxd(movie: dict, cache_days: int = 7) -> str | None:
    title, year = movie.get("title"), movie.get("year")
    if not title:
        return None

    key = f"{title.strip().lower()}|{year or ''}"
    fresh, cached = _cache.lookup(key, cache_days)
    if fresh:
        return cached

    try:
        result = _fetch_letterboxd(title, year)
    except Exception as err:
        logger.error(f"Error fetching Letterboxd rating for {title}: {err}")
        result = None

    if result is None and cached is not None:
        return cached  # refresh failed: keep the last known rating, retry next run
    _cache.store(key, result)
    return result
