"""Webhook server: processes movies as Plex announces they were added.

Point a Plex webhook at:

    http://<host>:<port>/edition-manager?token=<webhook secret>

The secret lives in config.ini ([webhook] secret) and is generated automatically
the first time the server starts. Requests without the right secret are rejected,
so other devices on the network cannot trigger processing.
"""

from __future__ import annotations

import datetime as dt
import hmac
import json
import logging
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, jsonify, request

from . import config, history, processor
from .cli import connect
from .logutil import setup_console, setup_logging
from .net import WEBHOOK_PATH, webhook_url
from .plex import validate_rating_key

logger = logging.getLogger(__name__)

app = Flask(__name__)
# Plex sends a poster thumbnail with some events; anything far larger is not Plex.
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
logging.getLogger("werkzeug").setLevel(logging.WARNING)

EXECUTOR = ThreadPoolExecutor(max_workers=2)
MAX_PENDING = 50          # queued + running jobs; beyond this new requests get 503
ADD_WINDOW_MINUTES = 10   # ignore "library.new" events older than this

_pending = threading.BoundedSemaphore(MAX_PENDING)


class BoundedExpiringSet:
    """Set with max size and TTL, for deduplicating webhook deliveries."""

    def __init__(self, maxsize: int = 1000, ttl_seconds: int = 3600):
        self._data: OrderedDict = OrderedDict()  # key -> expiration timestamp
        self._maxsize = maxsize
        self._ttl = ttl_seconds
        self._lock = threading.Lock()

    def add(self, key) -> bool:
        """Returns True if newly added, False if already present."""
        now = dt.datetime.now(dt.timezone.utc).timestamp()
        with self._lock:
            for k in [k for k, exp in self._data.items() if exp <= now]:
                del self._data[k]
            if key in self._data:
                return False
            while len(self._data) >= self._maxsize:
                self._data.popitem(last=False)
            self._data[key] = now + self._ttl
            return True

    def discard(self, key) -> None:
        with self._lock:
            self._data.pop(key, None)


_seen = BoundedExpiringSet()


def _parse_added_at(value) -> dt.datetime | None:
    try:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
            ts = float(value)
            if ts > 1e12:  # milliseconds
                ts /= 1000.0
            return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc)
        if isinstance(value, str):
            return dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00")).astimezone(dt.timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    return None


def _authorized(secret: str) -> bool:
    """Constant-time check of the ?token= query parameter (or X-Webhook-Token header)."""
    supplied = request.args.get("token") or request.headers.get("X-Webhook-Token") or ""
    return bool(secret) and hmac.compare_digest(supplied.encode(), secret.encode())


def _process_movie(rating_key: str) -> None:
    """Background job: process one movie and record it. Never lets an error vanish."""
    started = dt.datetime.now()
    status, counts, detail = "failed", None, ""
    try:
        # Reload config each time so settings changes apply without a restart.
        cfg = config.load()
        plex = connect(cfg)
        counts = processor.process_one(cfg, plex, rating_key)
        if counts is None:
            detail = f"Movie {rating_key} was not found in Plex."
        else:
            status = "errors" if counts.get(processor.FAILED) else "success"
    except SystemExit as err:  # connect() exits when the server is unreachable
        detail = f"Could not connect to the Plex server: {err.code}"
        logger.error(f"Webhook job for ratingKey={rating_key} failed: {detail}")
    except BaseException as err:
        detail = f"{type(err).__name__}: {err}"
        logger.exception(f"Webhook job for ratingKey={rating_key} failed: {detail}")
    finally:
        if status == "failed":
            _seen.discard(rating_key)  # let Plex's next delivery retry it
        history.record("webhook", "webhook", status, started, counts=counts,
                       detail=detail or f"ratingKey {rating_key}")
        _pending.release()


@app.route("/healthz", methods=["GET"])
def health():
    return jsonify(ok=True), 200


@app.route(WEBHOOK_PATH, methods=["POST"])
def edition_manager():
    if not _authorized(config.load().webhook_secret):
        logger.warning(f"Rejected webhook from {request.remote_addr}: missing or wrong token. "
                       "Make sure the Plex webhook URL includes ?token=<your webhook secret>.")
        return jsonify(error="unauthorized"), 401

    payload_text = request.form.get("payload")
    if not payload_text:
        return jsonify(error="missing payload"), 400
    try:
        data = json.loads(payload_text)
    except ValueError:
        return jsonify(error="invalid json"), 400
    if not isinstance(data, dict):
        return jsonify(error="payload must be a JSON object"), 400

    metadata = data.get("Metadata")
    if not isinstance(metadata, dict):
        return jsonify(ignored=True), 202
    if data.get("event") != "library.new" or metadata.get("type") != "movie":
        return jsonify(ignored=True), 202
    try:
        rating_key = validate_rating_key(metadata.get("ratingKey"))
    except ValueError:
        return jsonify(error="invalid ratingKey"), 400

    added_at = metadata.get("addedAt")
    added_dt = _parse_added_at(added_at)
    if added_dt is None:
        logger.warning(f"Could not parse addedAt {str(added_at)[:40]!r}; proceeding anyway")
    elif dt.datetime.now(dt.timezone.utc) - added_dt > dt.timedelta(minutes=ADD_WINDOW_MINUTES):
        logger.info(f"Ignoring stale item (addedAt={str(added_at)[:40]})")
        return jsonify(ignored_stale=True), 202

    if not _seen.add(rating_key):
        return jsonify(duplicate=True), 202
    if not _pending.acquire(blocking=False):
        _seen.discard(rating_key)
        logger.warning("Webhook queue is full; asking the sender to retry later.")
        return jsonify(error="busy"), 503

    try:
        EXECUTOR.submit(_process_movie, rating_key)
    except RuntimeError:
        _pending.release()
        _seen.discard(rating_key)
        return jsonify(error="shutting down"), 503
    return jsonify(queued=True, ratingKey=rating_key), 202


def main() -> None:
    setup_console()
    setup_logging(log_file="webhook.log")
    cfg = config.load()
    if config.ensure_webhook_secret(cfg):
        logger.info("Generated a new webhook secret and saved it to config.ini.")
    connect(cfg)  # fail fast if the server is unreachable

    from waitress import serve

    logger.info(f"Webhook server listening on {cfg.webhook_host}:{cfg.webhook_port}")
    logger.info(f"Plex webhook URL: {webhook_url(cfg, include_secret=False)}?token=<secret from config.ini>")
    serve(app, host=cfg.webhook_host, port=cfg.webhook_port)


if __name__ == "__main__":
    main()
