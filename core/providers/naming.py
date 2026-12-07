"""Isolate the "release tags" part of a movie filename.

Filename detectors (Cut, Release, Source, DynamicRange) used to scan the whole
filename, so words in the movie's *title* triggered false tags: "Uncut Gems"
became "Unrated", "The International" became "Theatrical Cut", "Eureka" became
"Masters of Cinema". Release tags almost always follow the year:

    Seven.Samurai.1954.Criterion.1080p.BluRay.mkv   ->  ".Criterion.1080p.BluRay"
    Blade Runner (1982) {edition-Final Cut}.mkv      ->  " {edition-Final Cut}"

so detectors look only at what comes after it. Bracketed groups before the
year are kept too, for names like "Blade Runner (Final Cut) (1982).mkv".
"""

from __future__ import annotations

import re

_YEAR = re.compile(r"(?<![0-9a-z])(?:19|20)\d{2}(?![0-9a-z])", re.IGNORECASE)
_BRACKETED = re.compile(r"\([^()]*\)|\[[^\[\]]*\]|\{[^{}]*\}")
_EXTENSION = re.compile(r"\.[a-z0-9]{2,4}$", re.IGNORECASE)
_WORD = re.compile(r"[a-z0-9]+", re.IGNORECASE)


def _strip_extension(name: str) -> str:
    return _EXTENSION.sub("", name)


def _year_split(stem: str, year) -> int | None:
    """Index just past the year token that separates title from tags, or None."""
    matches = list(_YEAR.finditer(stem))
    if not matches:
        return None
    if year:
        known = [m for m in matches if m.group(0) == str(year)]
        if known:  # prefer the movie's own year: "Blade.Runner.2049.2017" splits at 2017
            return known[-1].end()
    if len(matches) == 1 and matches[0].start() == 0:
        return None  # the whole title is a year-like number, e.g. "1917.mkv"
    return matches[-1].end()


def _after_title(stem: str, title: str | None) -> str | None:
    """Text after a leading movie title, or None if the filename does not start with it."""
    words = _WORD.findall(title or "")
    if not words:
        return None
    pattern = r"^[^a-z0-9]*" + r"[^a-z0-9]*".join(re.escape(w) for w in words)
    match = re.match(pattern, stem, re.IGNORECASE)
    return stem[match.end():] if match else None


def tag_text(file_name: str, title: str | None = None, year=None) -> str:
    """The portion of `file_name` that holds release tags rather than the movie title."""
    stem = _strip_extension(file_name or "")
    split = _year_split(stem, year)
    if split is not None:
        before = " ".join(g for g in _BRACKETED.findall(stem[:split]) if not _YEAR.fullmatch(g.strip("()[]{} ")))
        after = stem[split:].lstrip(")]}")  # drop the bracket that closed "(1982)"
        return f"{before} {after}".strip()
    after = _after_title(stem, title)
    if after is not None:
        return after.strip()
    return stem  # no year and no recognisable title: fall back to the whole name
