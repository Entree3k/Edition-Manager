"""Builds an edition title for one movie: run providers, then format the results."""

from __future__ import annotations

import logging
import re

from .config import Config
from .providers import PROVIDERS, TEMPLATE_VARS, MovieContext

logger = logging.getLogger(__name__)


def run_providers(ctx: MovieContext) -> dict[str, str]:
    """Run the configured detector modules; return {module_name: value} for hits."""
    results = {}
    for name in ctx.config.modules:
        fn = PROVIDERS.get(name)
        if fn is None:
            logger.warning(f"Unknown module: {name}")
            continue
        try:
            value = fn(ctx)
            if value:
                results[name] = value
        except Exception as err:
            title = ctx.movie.get("title", "Unknown")
            logger.error(f"Error in module {name} for {title}: {err}")
    return results


# Separator symbols cleaned up in custom templates when a value is empty.
_TEMPLATE_SEPARATORS = ("•", "·", "-", "|", "/", ",")


def _collapse_separators(title: str, separator: str) -> str:
    """Remove separators left dangling or doubled by empty template values."""
    symbols = dict.fromkeys((separator.strip(),) + _TEMPLATE_SEPARATORS)
    title = re.sub(r"\s{2,}", " ", title).strip()
    for sym in filter(None, symbols):
        esc = re.escape(sym)
        joiner = f"{sym} " if sym == "," else f" {sym} "
        # Two or more separators in a row (with any spacing) become one.
        title = re.sub(rf"(?:\s*{esc}\s*){{2,}}", joiner, title)
        # A separator at the very start or end has nothing to separate.
        title = re.sub(rf"^(?:\s*{esc}\s*)+|(?:\s*{esc}\s*)+$", "", title)
    return title.strip()


def _truncate(title: str, max_length: int, separator: str) -> str:
    """Shorten to at most max_length characters, preferring to cut at a separator or space."""
    if max_length <= 0 or len(title) <= max_length:
        return title
    if max_length <= 3:
        return title[:max_length]
    room = max_length - 3  # leave space for "..."
    head = title[:room]
    if len(title) > room and title[room] not in " " + separator.strip():
        # Mid-word: back up to the last separator, else the last space.
        sep = separator.strip()
        cut = head.rfind(f" {sep} ") if sep else -1
        if cut <= 0:
            cut = head.rfind(" ")
        if cut > 0:
            head = head[:cut]
    head = head.rstrip(" " + separator.strip())
    return (head or title[:room]) + "..."


def format_title(results: dict[str, str], cfg: Config) -> str:
    """Join provider results into an edition title (auto mode or custom template)."""
    if cfg.template_format.lower() == "auto":
        # Join non-empty results in module order, deduplicated.
        tags = [results[m] for m in cfg.modules if results.get(m)]
        title = cfg.separator.join(dict.fromkeys(tags))
    else:
        title = cfg.template_format
        for module, var in TEMPLATE_VARS.items():
            title = title.replace("{" + var + "}", results.get(module, "") or "")
        title = _collapse_separators(title, cfg.separator)

    return _truncate(title, cfg.max_length, cfg.separator)
