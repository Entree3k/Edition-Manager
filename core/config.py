"""Application configuration: a single dataclass loaded from / saved to config.ini.

The file format is unchanged from v1, so an existing config.ini keeps working.
"""

from __future__ import annotations

import logging
import re
import secrets
from configparser import ConfigParser
from dataclasses import dataclass, field
from pathlib import Path

from .paths import CONFIG_FILE

logger = logging.getLogger(__name__)

# All available detector modules, in default display order.
ALL_MODULES = [
    "AudioChannels", "AudioCodec", "Bitrate", "ContentRating", "Country", "Cut",
    "Director", "Duration", "DurationMinutes", "DynamicRange", "FrameRate", "Genre",
    "Language", "Rating", "Release", "Resolution", "ShortFilm", "Size",
    "Source", "SpecialFeatures", "Studio", "VideoCodec", "Writer",
]

DEFAULT_SEPARATOR = " • "
PLACEHOLDER_ADDRESS = "http://SERVER-IP:32400"


@dataclass
class Config:
    # [server]
    address: str = ""
    token: str = ""
    skip_libraries: set[str] = field(default_factory=set)
    # [modules]
    modules: list[str] = field(default_factory=lambda: ["Cut", "Release"])
    # [language]
    excluded_languages: set[str] = field(default_factory=set)
    skip_multiple_audio_tracks: bool = False
    # [rating]
    rating_source: str = "imdb"
    rotten_tomatoes_type: str = "critic"
    tmdb_api_key: str = ""
    letterboxd_cache_days: int = 7
    # [performance]
    max_workers: int = 8
    batch_size: int = 25
    metadata_batch_size: int = 50
    # [template]
    template_format: str = "auto"
    separator: str = DEFAULT_SEPARATOR
    max_length: int = 0
    # [webhook]
    webhook_enabled: bool = False
    webhook_host: str = "0.0.0.0"
    webhook_port: int = 5000
    webhook_secret: str = ""
    # [appearance]
    primary_color: str = "#6750A4"
    dark_mode: bool = True
    # [scheduler]
    scheduler_enabled: bool = False
    scheduler_cron: str = "0 3 * * *"
    scheduler_last_run: str = ""


def _split_list(raw: str) -> list[str]:
    return [item.strip() for item in re.split(r"[;,；]", raw) if item.strip()]


def _parser() -> ConfigParser:
    # Interpolation off: a literal '%' (e.g. in a separator or "{rating}%"
    # template) must not be treated as a variable reference.
    return ConfigParser(interpolation=None)


def _get_int(parser: ConfigParser, section: str, key: str, default: int,
             minimum: int | None = None, maximum: int | None = None) -> int:
    """Read an integer, falling back to the default if the value is not a number."""
    raw = parser.get(section, key, fallback="").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        logger.warning(f"config.ini [{section}] {key} = '{raw}' is not a number; using {default}")
        value = default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _get_bool(parser: ConfigParser, section: str, key: str, default: bool) -> bool:
    try:
        return parser.getboolean(section, key, fallback=default)
    except ValueError:
        logger.warning(f"config.ini [{section}] {key} is not yes/no; using {'yes' if default else 'no'}")
        return default


def load(path: Path = CONFIG_FILE) -> Config:
    parser = _parser()
    parser.read(path, encoding="utf-8")
    cfg = Config()

    cfg.address = parser.get("server", "address", fallback="").strip().rstrip("/")
    cfg.token = parser.get("server", "token", fallback="").strip()
    cfg.skip_libraries = set(_split_list(parser.get("server", "skip_libraries", fallback="")))

    order = _split_list(parser.get("modules", "order", fallback=""))
    if order:
        cfg.modules = order

    cfg.excluded_languages = set(_split_list(parser.get("language", "excluded_languages", fallback="")))
    cfg.skip_multiple_audio_tracks = _get_bool(parser, "language", "skip_multiple_audio_tracks", False)

    cfg.rating_source = parser.get("rating", "source", fallback="imdb").strip().lower()
    cfg.rotten_tomatoes_type = parser.get("rating", "rotten_tomatoes_type", fallback="critic").strip().lower()
    cfg.tmdb_api_key = parser.get("rating", "tmdb_api_key", fallback="").strip()
    cfg.letterboxd_cache_days = _get_int(parser, "rating", "letterboxd_cache_days", 7, 0, 365)

    cfg.max_workers = _get_int(parser, "performance", "max_workers", 8, 1, 256)
    cfg.batch_size = _get_int(parser, "performance", "batch_size", 25, 1, 5000)
    cfg.metadata_batch_size = _get_int(parser, "performance", "metadata_batch_size", 50, 1, 500)

    cfg.template_format = parser.get("template", "format", fallback="auto").strip() or "auto"
    separator = parser.get("template", "separator", fallback=DEFAULT_SEPARATOR)
    # ConfigParser strips surrounding whitespace; restore spacing around a bare symbol.
    if not separator.strip():
        separator = DEFAULT_SEPARATOR
    elif separator == separator.strip():
        separator = f" {separator} "
    cfg.separator = separator
    cfg.max_length = _get_int(parser, "template", "max_length", 0, 0)

    cfg.webhook_enabled = _get_bool(parser, "webhook", "enabled", False)
    cfg.webhook_host = parser.get("webhook", "host", fallback="0.0.0.0").strip() or "0.0.0.0"
    cfg.webhook_port = _get_int(parser, "webhook", "port", 5000, 1, 65535)
    cfg.webhook_secret = parser.get("webhook", "secret", fallback="").strip()

    cfg.primary_color = parser.get("appearance", "primary_color", fallback="#6750A4").strip()
    cfg.dark_mode = _get_bool(parser, "appearance", "dark_mode", True)

    cfg.scheduler_enabled = _get_bool(parser, "scheduler", "enabled", False)
    cfg.scheduler_cron = parser.get("scheduler", "cron", fallback="0 3 * * *").strip()
    cfg.scheduler_last_run = parser.get("scheduler", "last_run", fallback="")

    return cfg


def save(cfg: Config, path: Path = CONFIG_FILE) -> None:
    parser = _parser()
    parser["server"] = {
        "address": cfg.address,
        "token": cfg.token,
        "skip_libraries": ";".join(sorted(cfg.skip_libraries)),
    }
    parser["modules"] = {"order": ";".join(cfg.modules)}
    parser["language"] = {
        "excluded_languages": ", ".join(sorted(cfg.excluded_languages)),
        "skip_multiple_audio_tracks": "yes" if cfg.skip_multiple_audio_tracks else "no",
    }
    parser["rating"] = {
        "source": cfg.rating_source,
        "rotten_tomatoes_type": cfg.rotten_tomatoes_type,
        "tmdb_api_key": cfg.tmdb_api_key,
        "letterboxd_cache_days": str(cfg.letterboxd_cache_days),
    }
    parser["performance"] = {
        "max_workers": str(cfg.max_workers),
        "batch_size": str(cfg.batch_size),
        "metadata_batch_size": str(cfg.metadata_batch_size),
    }
    parser["template"] = {
        "format": cfg.template_format,
        "separator": cfg.separator.strip() or DEFAULT_SEPARATOR.strip(),
        "max_length": str(cfg.max_length),
    }
    parser["webhook"] = {
        "enabled": "yes" if cfg.webhook_enabled else "no",
        "host": cfg.webhook_host,
        "port": str(cfg.webhook_port),
        "secret": cfg.webhook_secret,
    }
    parser["appearance"] = {
        "primary_color": cfg.primary_color,
        "dark_mode": "yes" if cfg.dark_mode else "no",
    }
    parser["scheduler"] = {
        "enabled": "yes" if cfg.scheduler_enabled else "no",
        "cron": cfg.scheduler_cron,
        "last_run": cfg.scheduler_last_run,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        parser.write(f)
    tmp.replace(path)


def needs_setup(cfg: Config) -> bool:
    """True when the server connection has never been configured."""
    return not cfg.token or not cfg.address or cfg.address == PLACEHOLDER_ADDRESS


def new_webhook_secret() -> str:
    return secrets.token_urlsafe(24)


def ensure_webhook_secret(cfg: Config, path: Path = CONFIG_FILE) -> bool:
    """Generate and persist a webhook secret if none exists. Returns True if one was created."""
    if cfg.webhook_secret:
        return False
    cfg.webhook_secret = new_webhook_secret()
    # Re-read before saving so we only add the secret and never clobber other changes.
    current = load(path)
    if current.webhook_secret:
        cfg.webhook_secret = current.webhook_secret
        return False
    current.webhook_secret = cfg.webhook_secret
    save(current, path)
    return True
