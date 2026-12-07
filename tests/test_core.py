"""Config, title formatting, cron and filename-tag tests."""

from dataclasses import replace
from datetime import datetime

import pytest

from core import config, cron
from core.config import Config
from core.editions import format_title
from core.providers.naming import tag_text


# ---- config ----------------------------------------------------------------------

def test_percent_sign_round_trips(tmp_path):
    path = tmp_path / "c.ini"
    config.save(replace(Config(), separator=" % ", template_format="{rating}%"), path)
    loaded = config.load(path)
    assert loaded.separator == " % "
    assert loaded.template_format == "{rating}%"


def test_bad_numbers_fall_back_and_clamp(tmp_path):
    path = tmp_path / "c.ini"
    path.write_text("[performance]\nmax_workers = abc\nbatch_size = 0\n[webhook]\nport = 99999\n", encoding="utf-8")
    cfg = config.load(path)
    assert cfg.max_workers == 8
    assert cfg.batch_size == 1
    assert cfg.webhook_port == 65535


def test_ensure_webhook_secret_generates_once(tmp_path):
    path = tmp_path / "c.ini"
    config.save(Config(address="http://x"), path)
    cfg = config.load(path)
    assert config.ensure_webhook_secret(cfg, path) is True
    secret = config.load(path).webhook_secret
    assert len(secret) >= 24
    assert config.ensure_webhook_secret(config.load(path), path) is False
    assert config.load(path).webhook_secret == secret


def test_needs_setup():
    assert config.needs_setup(Config())
    assert config.needs_setup(Config(address=config.PLACEHOLDER_ADDRESS, token="t"))
    assert not config.needs_setup(Config(address="http://1.2.3.4:32400", token="t"))


# ---- format_title ------------------------------------------------------------------

RESULTS = {"Cut": "Director's Cut", "Release": "Criterion"}
AUTO = replace(Config(), modules=["Cut", "Release"])


@pytest.mark.parametrize("max_length", [1, 2, 3, 4, 10, 17, 20, 25])
def test_truncation_never_exceeds_max_length(max_length):
    title = format_title(RESULTS, replace(AUTO, max_length=max_length))
    assert len(title) <= max_length


def test_truncation_prefers_separator_boundary():
    assert format_title(RESULTS, replace(AUTO, max_length=20)) == "Director's Cut..."


def test_template_collapses_default_bullet_separator():
    cfg = replace(AUTO, modules=["Cut", "Release", "Resolution"],
                  template_format="{cut} • {release} • {resolution}")
    assert format_title({"Cut": "Extended", "Resolution": "4K"}, cfg) == "Extended • 4K"
    assert format_title({"Resolution": "4K"}, cfg) == "4K"
    assert format_title({"Cut": "Extended"}, cfg) == "Extended"


def test_template_keeps_hyphenated_values():
    cfg = replace(AUTO, template_format="{source} - {cut}")
    assert format_title({"Source": "Blu-ray"}, cfg) == "Blu-ray"


# ---- cron --------------------------------------------------------------------------

@pytest.mark.parametrize("expr,when,expected", [
    ("0 3 * * *", datetime(2026, 1, 1, 3, 0), True),
    ("0 3 * * *", datetime(2026, 1, 1, 3, 1), False),
    ("0-30/15 * * * *", datetime(2026, 1, 1, 3, 15), True),
    ("0-30/15 * * * *", datetime(2026, 1, 1, 3, 45), False),
    ("1-5,10 * * * *", datetime(2026, 1, 1, 3, 10), True),
    ("0 3 * * 7", datetime(2026, 12, 6, 3, 0), True),         # Sunday as 7
    ("0 3 * * 0", datetime(2026, 12, 6, 3, 0), True),         # Sunday as 0
    ("0 3 1 * 1", datetime(2026, 12, 7, 3, 0), True),         # Monday (not the 1st): OR rule
    ("0 3 1 * 1", datetime(2026, 12, 8, 3, 0), False),
    ("0 */6 * * *", datetime(2026, 1, 1, 12, 0), True),
    ("0 3 */2 * *", datetime(2026, 1, 3, 3, 0), True),        # days 1,3,5... ("*" form: AND rule)
])
def test_cron_matching(expr, when, expected):
    assert cron.matches_now(expr, when) is expected


@pytest.mark.parametrize("expr", ["", "* * * *", "60 * * * *", "* 24 * * *", "*/0 * * * *", "a * * * *", "5-1 * * * *"])
def test_cron_invalid(expr):
    assert not cron.is_valid(expr)
    assert cron.matches_now(expr, datetime(2026, 1, 1)) is False


# ---- filename tag text --------------------------------------------------------------

@pytest.mark.parametrize("name,title,year,expected", [
    ("Seven.Samurai.1954.Criterion.1080p.BluRay.mkv", "Seven Samurai", 1954, ".Criterion.1080p.BluRay"),
    ("Uncut.Gems.2019.1080p.mkv", "Uncut Gems", 2019, ".1080p"),
    ("Blade.Runner.2049.2017.2160p.mkv", "Blade Runner 2049", 2017, ".2160p"),
    ("Blade Runner (Final Cut) (1982).mkv", "Blade Runner", 1982, "(Final Cut)"),
    ("2001.A.Space.Odyssey.1968.Remastered.mkv", "2001: A Space Odyssey", 1968, ".Remastered"),
    ("1917.mkv", "1917", 2019, ""),
    ("The Arrow Directors Cut.mkv", "The Arrow", None, "Directors Cut"),
    ("random.release.mkv", "Something Else", None, "random.release"),
])
def test_tag_text(name, title, year, expected):
    assert tag_text(name, title, year) == expected
