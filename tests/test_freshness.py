"""Tests for polestar.freshness: check_and_notify transitions, privacy, error handling, and --check CLI."""

import sqlite3
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from polestar import freshness
from polestar.collect import connect

HB = "https://hc.test/uuid"
NTFY = "https://ntfy.test/topic"


@pytest.fixture
def db(tmp_path: Path) -> sqlite3.Connection:
    return connect(str(tmp_path / "t.db"))


Call = tuple[str, str, dict[str, str], str]  # method, url, headers, body
Recorder = tuple[Callable[..., httpx.Client], list[Call]]


@pytest.fixture
def recorder() -> Recorder:
    calls = []

    def make(fail: bool = False) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            calls.append((request.method, str(request.url), dict(request.headers), request.content.decode()))
            if fail:
                raise httpx.ConnectError("offline", request=request)
            return httpx.Response(200)

        return httpx.Client(transport=httpx.MockTransport(handler))

    return make, calls


def set_last_ok(db: sqlite3.Connection, ts: float) -> None:
    db.execute("INSERT INTO poll_status VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET last_ok = excluded.last_ok", (ts,))
    db.commit()


def test_before_first_poll_does_nothing(db: sqlite3.Connection, recorder: Recorder) -> None:
    make, calls = recorder
    cfg = {"alerts": {"stale_hours": 6}}
    assert (
        freshness.check_and_notify(db, cfg, was_stale=False, heartbeat_url=HB, notify_url=NTFY, now=1000, http=make())
        is False
    )
    assert calls == []


def test_fresh_pings_heartbeat_only(db: sqlite3.Connection, recorder: Recorder) -> None:
    make, calls = recorder
    set_last_ok(db, 1000)
    cfg = {"alerts": {"stale_hours": 6}}
    assert (
        freshness.check_and_notify(db, cfg, was_stale=False, heartbeat_url=HB, notify_url=NTFY, now=1600, http=make())
        is False
    )
    assert [(m, u) for m, u, _, _ in calls] == [("GET", HB)]


def test_stale_pings_fail_and_notifies_once(db: sqlite3.Connection, recorder: Recorder) -> None:
    make, calls = recorder
    set_last_ok(db, 0)
    cfg = {"alerts": {"stale_hours": 6}}
    http = make()

    assert (
        freshness.check_and_notify(db, cfg, was_stale=False, heartbeat_url=HB, notify_url=NTFY, now=7 * 3600, http=http)
        is True
    )
    assert (
        freshness.check_and_notify(db, cfg, was_stale=True, heartbeat_url=HB, notify_url=NTFY, now=8 * 3600, http=http)
        is True
    )

    gets = [u for m, u, _, _ in calls if m == "GET"]
    posts = [(u, h, b) for m, u, h, b in calls if m == "POST"]
    assert gets == [f"{HB}/fail", f"{HB}/fail"]
    assert len(posts) == 1
    assert posts[0][0] == NTFY
    assert posts[0][1]["title"] == "Polestar data is stale"
    assert "7 h (limit 6 h)" in posts[0][2]


def test_recovery_notifies_once(db: sqlite3.Connection, recorder: Recorder) -> None:
    make, calls = recorder
    set_last_ok(db, 990)
    cfg = {"alerts": {"stale_hours": 6}}
    http = make()

    assert (
        freshness.check_and_notify(db, cfg, was_stale=True, heartbeat_url=HB, notify_url=NTFY, now=1000, http=http)
        is False
    )
    assert (
        freshness.check_and_notify(db, cfg, was_stale=False, heartbeat_url=HB, notify_url=NTFY, now=1060, http=http)
        is False
    )

    posts = [(h["title"], b) for m, _, h, b in calls if m == "POST"]
    assert posts == [("Polestar data is flowing again", "the collector is polling normally")]


def test_respects_config_stale_hours(db: sqlite3.Connection, recorder: Recorder) -> None:
    make, calls = recorder
    set_last_ok(db, 0)
    cfg = {"alerts": {"stale_hours": 2}}
    assert (
        freshness.check_and_notify(
            db, cfg, was_stale=False, heartbeat_url="", notify_url=NTFY, now=3 * 3600, http=make()
        )
        is True
    )
    assert len(calls) == 1 and calls[0][0] == "POST" and "(limit 2 h)" in calls[0][3]


def test_notification_contains_no_db_data(db: sqlite3.Connection, recorder: Recorder) -> None:
    make, calls = recorder
    db.execute("INSERT INTO snapshots VALUES ('SECRET_VIN_123', 'battery', 'e1', 100, NULL, '{\"secret\": true}')")
    set_last_ok(db, 0)
    cfg = {"alerts": {"stale_hours": 1}}
    freshness.check_and_notify(db, cfg, was_stale=False, heartbeat_url=HB, notify_url=NTFY, now=2 * 3600, http=make())
    for _, url, headers, body in calls:
        assert "SECRET_VIN_123" not in url + str(headers) + body


def test_network_errors_are_swallowed(db: sqlite3.Connection, recorder: Recorder) -> None:
    make, _ = recorder
    set_last_ok(db, 0)
    cfg = {"alerts": {"stale_hours": 1}}
    assert (
        freshness.check_and_notify(
            db, cfg, was_stale=False, heartbeat_url=HB, notify_url=NTFY, now=2 * 3600, http=make(fail=True)
        )
        is True
    )


@pytest.mark.parametrize("last_ok,expected_code", [(None, 0), (2 * 3600, 0), (0, 1)])
def test_check_cli_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, last_ok: float | None, expected_code: int
) -> None:
    db_path = tmp_path / "t.db"
    db = connect(str(db_path))
    if last_ok is not None:
        set_last_ok(db, last_ok)
    db.close()

    monkeypatch.setattr("polestar.collect.DB_PATH", str(db_path))
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "missing.toml"))
    monkeypatch.setattr(freshness.time, "time", lambda: 7 * 3600)
    monkeypatch.setattr("sys.argv", ["freshness", "--check"])
    with pytest.raises(SystemExit) as exc:
        freshness.main()
    assert exc.value.code == expected_code


def test_alert_urls_from_toml_and_env_override(
    db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorder: Recorder
) -> None:
    from polestar import config

    make, calls = recorder
    set_last_ok(db, 0)
    cfg_path = tmp_path / "c.toml"
    cfg_path.write_text(f"""
[alerts]
stale_hours = 1
heartbeat_url = "{HB}"
notify_url = "{NTFY}"
""")
    monkeypatch.setenv("CONFIG_PATH", str(cfg_path))
    monkeypatch.delenv("ALERTS_HEARTBEAT_URL", raising=False)
    monkeypatch.delenv("ALERTS_NOTIFY_URL", raising=False)
    freshness.check_and_notify(db, config.load(), was_stale=False, now=2 * 3600, http=make())
    assert [(m, u) for m, u, _, _ in calls] == [("GET", f"{HB}/fail"), ("POST", NTFY)]

    calls.clear()
    monkeypatch.setenv("ALERTS_NOTIFY_URL", "https://ntfy-env.test/topic")
    freshness.notify("Hi", "Body", http=make())
    assert [(m, u) for m, u, _, _ in calls] == [("POST", "https://ntfy-env.test/topic")]
