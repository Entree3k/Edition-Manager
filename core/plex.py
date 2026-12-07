"""Plex HTTP API client. The single place that talks to the Plex server."""

from __future__ import annotations

import logging
import threading

import requests

from . import net

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = 30


def validate_rating_key(rating_key) -> str:
    """Return the ratingKey as a string, or raise ValueError if it is not purely numeric.

    Plex ratingKeys are always integers. Rejecting anything else stops a crafted
    value (from a webhook payload or a backup file) from steering requests to
    other Plex API paths, since the key is interpolated into the URL.
    """
    key = str(rating_key).strip() if isinstance(rating_key, (str, int)) and not isinstance(rating_key, bool) else ""
    if not key.isascii() or not key.isdigit():
        raise ValueError(f"Invalid ratingKey: {str(rating_key)[:40]!r}")
    return key


def edition_locked(movie: dict) -> bool | None:
    """Whether Plex reports the editionTitle field as locked (None if unknown)."""
    fields = movie.get("Field")
    if not isinstance(fields, list):
        return None
    return any(f.get("name") == "editionTitle" and f.get("locked") for f in fields if isinstance(f, dict))


class PlexClient:
    """Thin client around the Plex HTTP API with per-thread connection pooling."""

    def __init__(self, address: str, token: str):
        self.address = address.rstrip("/")
        self.token = token
        self._local = threading.local()

    # ---- plumbing -------------------------------------------------------

    @property
    def _headers(self) -> dict:
        return {"X-Plex-Token": self.token, "Accept": "application/json"}

    def _session(self) -> requests.Session:
        if not hasattr(self._local, "session"):
            self._local.session = requests.Session()
        return self._local.session

    def _request(self, method: str, path: str, **kwargs) -> requests.Response:
        """Send a request with retry/backoff; raise for any final HTTP error status."""
        kwargs.setdefault("timeout", HTTP_TIMEOUT)
        resp = net.request(method, f"{self.address}{path}", session=self._session(), **kwargs)
        resp.raise_for_status()
        return resp

    def get_json(self, path: str, timeout: int = HTTP_TIMEOUT) -> dict:
        return self._request("GET", path, headers=self._headers, timeout=timeout).json()

    def put(self, path: str, params: dict) -> None:
        self._request("PUT", path, headers={"X-Plex-Token": self.token}, params=params)

    # ---- server / libraries ---------------------------------------------

    def server_name(self) -> str:
        # friendlyName only appears on the server root, not /library/sections.
        data = self.get_json("/")
        return data["MediaContainer"].get("friendlyName") or self.address

    def movie_sections(self) -> list[dict]:
        data = self.get_json("/library/sections")
        return [d for d in data["MediaContainer"].get("Directory", []) if d.get("type") == "movie"]

    def section_movies(self, section_key: str) -> list[dict]:
        data = self.get_json(f"/library/sections/{section_key}/all")
        return data.get("MediaContainer", {}).get("Metadata", []) or []

    def search_movies(self, title: str) -> list[dict]:
        """Search every movie library for a title. Returns simplified result dicts."""
        results = []
        for section in self.movie_sections():
            try:
                data = self.get_json(
                    f"/library/sections/{section['key']}/all?title={requests.utils.quote(title)}"
                )
            except Exception:
                continue
            for m in data.get("MediaContainer", {}).get("Metadata", []) or []:
                results.append({
                    "ratingKey": m.get("ratingKey"),
                    "title": m.get("title"),
                    "year": m.get("year"),
                    "thumb": m.get("thumb"),
                    "library": section.get("title"),
                })
        return results

    # ---- metadata ---------------------------------------------------------

    def metadata(self, rating_key) -> dict | None:
        data = self.get_json(f"/library/metadata/{validate_rating_key(rating_key)}")
        items = data.get("MediaContainer", {}).get("Metadata") or []
        return items[0] if items else None

    def metadata_batch(self, rating_keys: list, batch_size: int = 50) -> dict[str, dict]:
        """Fetch detailed metadata for many movies in few API calls.

        Plex accepts comma-separated ratingKeys, turning N calls into N/batch_size.
        Falls back to individual fetches if a batch fails.
        """
        result: dict[str, dict] = {}
        keys = [validate_rating_key(k) for k in rating_keys]
        for i in range(0, len(keys), max(1, batch_size)):
            batch = keys[i:i + batch_size]
            try:
                data = self.get_json(f"/library/metadata/{','.join(batch)}")
                for item in data.get("MediaContainer", {}).get("Metadata", []) or []:
                    result[str(item.get("ratingKey"))] = item
            except Exception as err:
                logger.warning(f"Batch metadata fetch failed ({len(batch)} keys): {err}")
                for key in batch:
                    try:
                        item = self.metadata(key)
                        if item:
                            result[key] = item
                    except Exception as err2:
                        logger.warning(f"Metadata fetch failed for {key}: {err2}")
        return result

    def extras(self, rating_key) -> list[dict]:
        try:
            data = self.get_json(f"/library/metadata/{validate_rating_key(rating_key)}/extras", timeout=8)
        except Exception:
            return []
        return data.get("MediaContainer", {}).get("Metadata", []) or []

    def image_bytes(self, path: str, timeout: int = 10) -> bytes:
        return self._request("GET", path, headers={"X-Plex-Token": self.token}, timeout=timeout).content

    # ---- edition titles ----------------------------------------------------

    def set_edition(self, rating_key, edition_title: str, previous: str | None = None) -> None:
        """Clear then set+lock the edition title (clearing first releases the lock).

        If setting the new title fails after the clear succeeded, the previous
        title (when known) is put back so the movie is not left without one.
        """
        key = validate_rating_key(rating_key)
        self.clear_edition(key)
        if not edition_title:
            return
        try:
            self.put(f"/library/metadata/{key}", {
                "type": 1, "id": key,
                "editionTitle.value": edition_title, "editionTitle.locked": 1,
            })
        except Exception:
            if previous:
                try:
                    self.restore_edition(key, previous)
                except Exception as err:
                    logger.warning(f"Could not roll back edition for {key}: {err}")
            raise

    def clear_edition(self, rating_key) -> None:
        key = validate_rating_key(rating_key)
        self.put(f"/library/metadata/{key}", {
            "type": 1, "id": key,
            "editionTitle.value": "", "editionTitle.locked": 0,
        })

    def restore_edition(self, rating_key, edition_title: str) -> None:
        """Set an edition title exactly as stored in a backup (locked only if non-empty)."""
        key = validate_rating_key(rating_key)
        self.put(f"/library/metadata/{key}", {
            "type": 1, "id": key,
            "editionTitle.value": edition_title,
            "editionTitle.locked": 1 if edition_title else 0,
        })
