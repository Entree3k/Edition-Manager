"""Processing, backups/undo, run history, retry/backoff, Plex client and webhook tests."""

import json
import time
from dataclasses import replace

import pytest
import requests

from core import backups, cli, history, net, processor
from core.config import Config
from core.plex import PlexClient, validate_rating_key
from conftest import FakePlex, movie

CFG = replace(Config(), modules=["Cut", "Resolution"], max_workers=2, batch_size=10)


# ---- skip unchanged titles -------------------------------------------------------------

def test_process_all_skips_unchanged_titles():
    plex = FakePlex({
        "1": movie("Aliens", 1986, "Aliens.1986.Directors.Cut.mkv", edition="Director's Cut • 1080p"),
        "2": movie("Heat", 1995, "Heat.1995.Extended.mkv", edition="old title"),
        "3": movie("Up", 2009, "Up.2009.mkv", edition=""),
    })
    plex.movies["3"]["Media"][0]["videoResolution"] = None
    counts = processor.process_all(CFG, plex)
    assert counts == {"unchanged": 2, "updated": 1}
    assert plex.writes == [("2", "Extended • 1080p")]


def test_unlocked_matching_title_is_rewritten_to_lock_it():
    m = movie("Aliens", 1986, "Aliens.1986.Directors.Cut.mkv", edition="Director's Cut • 1080p",
              Field=[{"name": "editionTitle", "locked": False}])
    plex = FakePlex({"1": m})
    assert processor.process_all(CFG, plex) == {"updated": 1}


def test_failed_write_is_counted():
    plex = FakePlex({"1": movie(edition="x")})
    plex.fail_writes = True
    assert processor.process_all(CFG, plex) == {"failed": 1}


# ---- restore / undo ----------------------------------------------------------------------

def test_restore_only_writes_differences(isolated_paths):
    plex = FakePlex({"1": movie(edition="A"), "2": movie(edition="B")})
    counts = backups._restore_editions(plex, {
        "1": {"editionTitle": "A"},            # already matches
        "2": {"editionTitle": "Old B"},        # needs restoring
        "3": {"editionTitle": "Gone"},         # movie no longer in Plex
        "../x": {"editionTitle": "evil"},      # rejected
    })
    assert counts == {"restored": 1, "unchanged": 1, "missing": 1, "invalid": 1, "failed": 0}
    assert plex.writes == [("2", "Old B")]


def test_restore_rejects_non_backup_files(isolated_paths):
    bad = isolated_paths / "bad.json"
    bad.write_text("[1, 2, 3]", encoding="utf-8")
    assert backups.restore_metadata(FakePlex(), bad) is None
    bad.write_text("not json", encoding="utf-8")
    assert backups.restore_metadata(FakePlex(), bad) is None


def test_process_all_aborts_when_undo_snapshot_fails(isolated_paths):
    plex = FakePlex({"1": movie(edition="keep me")})
    plex.fail_sections = True
    run = cli._guarded(processor.process_all, "processing")
    assert run(CFG, plex) is None
    assert plex.writes == []


def test_undo_round_trip(isolated_paths):
    plex = FakePlex({"1": movie("Heat", 1995, "Heat.1995.Extended.mkv", edition="before")})
    assert backups.create_undo_snapshot(plex) is not None
    processor.process_all(CFG, plex)
    assert plex.movies["1"]["editionTitle"] == "Extended • 1080p"
    assert backups.restore_undo_snapshot(plex)["restored"] == 1
    assert plex.movies["1"]["editionTitle"] == "before"


# ---- run history ---------------------------------------------------------------------------

def test_run_recorded_writes_history(isolated_paths, monkeypatch):
    monkeypatch.setattr(cli, "connect", lambda cfg: FakePlex({"1": movie(edition="x")}))
    monkeypatch.setenv(history.TRIGGER_ENV, "scheduler")
    assert cli._run_recorded("all", lambda cfg, plex: processor.process_all(CFG, plex)) == 0

    def fail(cfg, plex):
        raise RuntimeError("boom")
    assert cli._run_recorded("backup", fail) == 1

    entries = history.read()
    assert [e["operation"] for e in entries] == ["backup", "all"]  # newest first
    assert entries[0]["status"] == "failed" and "boom" in entries[0]["detail"]
    assert entries[1]["trigger"] == "scheduler" and entries[1]["counts"] == {"updated": 1}


def test_history_trims_old_records(isolated_paths, monkeypatch):
    from datetime import datetime
    monkeypatch.setattr(history, "MAX_BYTES", 2000)
    monkeypatch.setattr(history, "KEEP_RECORDS", 5)
    for i in range(30):
        history.record("one", "cli", "success", datetime.now(), detail=str(i))
    entries = history.read(limit=100)
    assert len(entries) <= 30 and entries[0]["detail"] == "29"
    assert len(history.HISTORY_FILE.read_text(encoding="utf-8").splitlines()) < 30


# ---- retry with backoff ------------------------------------------------------------------

class FakeSession:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def request(self, method, url, **kw):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        resp = requests.Response()
        resp.status_code = outcome
        return resp


@pytest.fixture
def no_sleep(monkeypatch):
    waits = []
    monkeypatch.setattr(net.time, "sleep", waits.append)
    return waits


def test_retry_recovers_from_transient_failures(no_sleep):
    session = FakeSession([requests.exceptions.ConnectionError(), 503, 200])
    assert net.request("GET", "http://x", session=session).status_code == 200
    assert session.calls == 3
    assert len(no_sleep) == 2 and no_sleep[1] > no_sleep[0]  # backoff grows


def test_retry_does_not_retry_client_errors(no_sleep):
    session = FakeSession([404])
    assert net.request("GET", "http://x", session=session).status_code == 404
    assert session.calls == 1 and no_sleep == []


def test_retry_gives_up_and_raises(no_sleep):
    session = FakeSession([requests.exceptions.Timeout()] * 4)
    with pytest.raises(requests.exceptions.Timeout):
        net.request("GET", "http://x", session=session)
    assert session.calls == 4


def test_retry_honours_retry_after(no_sleep, monkeypatch):
    resp = requests.Response()
    resp.status_code = 429
    resp.headers["Retry-After"] = "7"
    assert net._delay(0, resp) == 7.0


# ---- Plex client ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", ["1/../../:/prefs", "12?x=1", "", "abc", [1], None, True, "１２"])
def test_invalid_rating_keys_rejected(key):
    with pytest.raises(ValueError):
        validate_rating_key(key)


def test_valid_rating_keys():
    assert validate_rating_key(123) == "123"
    assert validate_rating_key(" 42 ") == "42"


def test_put_raises_on_http_error(monkeypatch, no_sleep):
    plex = PlexClient("http://plex", "t")
    monkeypatch.setattr(plex, "_session", lambda: FakeSession([500] * 4))
    with pytest.raises(requests.HTTPError):
        plex.clear_edition("1")


def test_set_edition_rolls_back_on_failure(monkeypatch):
    plex = PlexClient("http://plex", "t")
    puts = []

    def fake_put(path, params):
        puts.append(params["editionTitle.value"])
        if params["editionTitle.value"] == "New":
            raise requests.HTTPError("500")
    monkeypatch.setattr(plex, "put", fake_put)
    with pytest.raises(requests.HTTPError):
        plex.set_edition("1", "New", previous="Old")
    assert puts == ["", "New", "Old"]


# ---- webhook ---------------------------------------------------------------------------------

@pytest.fixture
def webhook_client(monkeypatch, isolated_paths):
    from core import config, webhook
    config.save(replace(Config(), webhook_secret="s3cret"), isolated_paths / "config.ini")
    real_load = config.load
    monkeypatch.setattr(webhook.config, "load", lambda: real_load(isolated_paths / "config.ini"))
    submitted = []
    monkeypatch.setattr(webhook.EXECUTOR, "submit", lambda fn, *a: submitted.append(a))
    monkeypatch.setattr(webhook, "_seen", webhook.BoundedExpiringSet())
    monkeypatch.setattr(webhook, "_pending", __import__("threading").BoundedSemaphore(3))
    return webhook.app.test_client(), submitted


def _post(client, payload, token="s3cret", raw=False):
    url = "/edition-manager" + (f"?token={token}" if token is not None else "")
    return client.post(url, data={"payload": payload if raw else json.dumps(payload)})


def _event(key="123"):
    return {"event": "library.new", "Metadata": {"type": "movie", "ratingKey": key, "addedAt": int(time.time())}}


def test_webhook_requires_secret(webhook_client):
    client, submitted = webhook_client
    assert _post(client, _event(), token=None).status_code == 401
    assert _post(client, _event(), token="wrong").status_code == 401
    assert _post(client, _event()).status_code == 202
    assert submitted == [("123",)]


def test_webhook_header_token_accepted(webhook_client):
    client, submitted = webhook_client
    resp = client.post("/edition-manager", data={"payload": json.dumps(_event())},
                       headers={"X-Webhook-Token": "s3cret"})
    assert resp.status_code == 202


def test_webhook_rejects_malformed_input(webhook_client):
    client, submitted = webhook_client
    assert _post(client, _event("1/../../:/prefs?x=")).status_code == 400
    assert _post(client, _event([1])).status_code == 400
    assert _post(client, [1, 2]).status_code == 400
    assert _post(client, "not json", raw=True).status_code == 400
    assert _post(client, {"event": "library.new", "Metadata": "x"}).status_code == 202
    huge = _event("9")
    huge["Metadata"]["addedAt"] = "9" * 30
    assert _post(client, huge).status_code == 202  # unparseable date: processed anyway, no crash
    assert submitted == [("9",)]


def test_webhook_queue_is_bounded(webhook_client):
    client, submitted = webhook_client
    codes = [_post(client, _event(str(i))).status_code for i in range(5)]
    assert codes == [202, 202, 202, 503, 503]


def test_webhook_job_failure_is_logged_and_recorded(isolated_paths, monkeypatch, caplog):
    from core import webhook
    monkeypatch.setattr(webhook, "connect", lambda cfg: (_ for _ in ()).throw(SystemExit("unreachable")))
    monkeypatch.setattr(webhook.config, "load", lambda: Config())
    webhook._pending.acquire()
    webhook._process_movie("55")
    assert "unreachable" in caplog.text
    entry = history.read()[0]
    assert entry["operation"] == "webhook" and entry["status"] == "failed"
