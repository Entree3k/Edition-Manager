"""Detector (provider) tests, including the Letterboxd rating cache."""

import time

import pytest

from core.providers import PROVIDERS, rating
from core.providers.extras import _classify
from conftest import ctx


def detect(module, file_name, title=None, year=None, **movie):
    return PROVIDERS[module](ctx(file_name, title=title, year=year, **movie))


# ---- title words no longer trigger tags ---------------------------------------------

@pytest.mark.parametrize("file_name,title,year", [
    ("Special.Forces.2011.1080p.mkv", "Special Forces", 2011),
    ("The.International.2009.mkv", "The International", 2009),
    ("Uncut.Gems.2019.mkv", "Uncut Gems", 2019),
    ("The.Ultimate.Gift.2006.mkv", "The Ultimate Gift", 2006),
    ("Assembly.2007.mkv", "Assembly", 2007),
])
def test_cut_ignores_title_words(file_name, title, year):
    assert detect("Cut", file_name, title, year) is None


@pytest.mark.parametrize("file_name,title,year", [
    ("The.Arrow.2019.mkv", "The Arrow", 2019),
    ("Imprint.2007.mkv", "Imprint", 2007),
    ("Eureka.2000.mkv", "Eureka", 2000),
    ("Radiance.2017.mkv", "Radiance", 2017),
])
def test_release_ignores_title_words(file_name, title, year):
    assert detect("Release", file_name, title, year) is None


def test_tags_after_year_still_detected():
    assert detect("Cut", "Aliens.1986.Directors.Cut.1080p.mkv", "Aliens", 1986) == "Director's Cut"
    assert detect("Cut", "Blade Runner (Final Cut) (1982).mkv", "Blade Runner", 1982) == "Final Cut"
    assert detect("Release", "Seven.Samurai.1954.Criterion.1080p.mkv", "Seven Samurai", 1954) == "Criterion"
    assert detect("Cut", "Uncut.Gems.2019.UNCUT.mkv", "Uncut Gems", 2019) == "Unrated"


def test_source_handles_underscores_and_title_words():
    assert detect("Source", "Movie_2010_BluRay_1080p.mkv", "Movie", 2010) == "Blu-ray"
    assert detect("Source", "Cam.2018.1080p.mkv", "Cam", 2018) is None
    assert detect("Source", "Movie.2010.WEB-DL.mkv", "Movie", 2010) == "Web-DL"
    assert detect("Source", "Movie.2010.BDRip.mkv", "Movie", 2010) == "Blu-ray Rip"


# ---- video ---------------------------------------------------------------------------

def test_resolution_order_and_case():
    media = [{"videoResolution": "4k"}, {"videoResolution": "1080"}, {"videoResolution": "720"}]
    assert detect("Resolution", "x.mkv", Media=media) == "720p · 1080p · 4K"


def test_dolby_vision_from_plex_dovi_fields():
    stream = {"streamType": 1, "DOVIPresent": True, "DOVIProfile": 8, "displayTitle": "4K (HEVC Main 10)"}
    media = [{"Part": [{"file": "a.mkv", "Stream": [stream]}]}]
    assert detect("DynamicRange", "a.mkv", Media=media) == "Dolby Vision"


def test_missing_part_size_does_not_crash():
    media = [{"bitrate": 5000, "Part": [{"size": None}]}]
    assert detect("Bitrate", "x.mkv", Media=media) is None
    assert detect("Size", "x.mkv", Media=media) is None


def test_extras_whole_word_matching():
    assert _classify({"title": "Spotlight on Aquaman"}) == "Special Features"
    assert _classify({"title": "TV Spot #2"}) == "Promo / TV Spot"
    assert _classify({"title": "Deleted Scenes"}) == "Deleted Scenes"


# ---- Letterboxd ------------------------------------------------------------------------

def test_letterboxd_tries_year_slug_first_and_checks_year(isolated_paths, monkeypatch):
    pages = {
        "https://letterboxd.com/film/dune-2021/": '<meta property="og:title" content="Dune (2021)" /> "ratingValue":3.9',
        "https://letterboxd.com/film/dune/": '<meta property="og:title" content="Dune (1984)" /> "ratingValue":2.86',
    }
    requested = []

    class Resp:
        def __init__(self, url):
            self.status_code = 200 if url in pages else 404
            self.text = pages.get(url, "")

    def fake_request(method, url, **kw):
        requested.append(url)
        return Resp(url)

    monkeypatch.setattr(rating.net, "request", fake_request)
    assert rating._letterboxd({"title": "Dune", "year": 2021}) == "3.9/5"
    assert requested[0].endswith("/dune-2021/")
    # The un-suffixed page is the 1984 film; the year check rejects it.
    assert rating._lb_rating_from_url("https://letterboxd.com/film/dune/", 2021) is None


def test_letterboxd_cache_reuses_then_refreshes(isolated_paths, monkeypatch):
    calls = []
    monkeypatch.setattr(rating, "_fetch_letterboxd", lambda t, y: calls.append(t) or "4.0/5")
    movie = {"title": "Heat", "year": 1995}

    assert rating._letterboxd(movie, cache_days=7) == "4.0/5"
    assert rating._letterboxd(movie, cache_days=7) == "4.0/5"
    assert len(calls) == 1  # second lookup served from cache

    rating._cache.save()
    reloaded = rating.RatingCache(rating._cache.path)
    assert reloaded.lookup("heat|1995", 7) == (True, "4.0/5")  # persisted to disk

    # Age the entry past its refresh window: it is fetched again.
    rating._cache._entries["heat|1995"]["fetched"] = time.time() - 8 * rating.DAY
    monkeypatch.setattr(rating, "_fetch_letterboxd", lambda t, y: calls.append(t) or "4.1/5")
    assert rating._letterboxd(movie, cache_days=7) == "4.1/5"
    assert len(calls) == 2


def test_letterboxd_keeps_stale_rating_when_refresh_fails(isolated_paths, monkeypatch):
    rating._cache.store("heat|1995", "4.0/5")
    rating._cache._entries["heat|1995"]["fetched"] = time.time() - 30 * rating.DAY
    monkeypatch.setattr(rating, "_fetch_letterboxd", lambda t, y: None)
    assert rating._letterboxd({"title": "Heat", "year": 1995}, cache_days=7) == "4.0/5"


def test_letterboxd_cache_clear(isolated_paths, monkeypatch):
    monkeypatch.setattr(rating, "_fetch_letterboxd", lambda t, y: "3.0/5")
    rating._letterboxd({"title": "A", "year": 2000})
    rating._cache.save()
    assert rating.letterboxd_cache_size() == 1
    rating.clear_letterboxd_cache()
    assert rating.letterboxd_cache_size() == 0
