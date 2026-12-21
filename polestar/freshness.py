"""How long ago the collector last got data from the API, plus health check and alerting.

`python -m polestar.freshness` prints the age in whole seconds, or `none` before the first successful poll.
`python -m polestar.freshness --check` exits 0 when healthy (or before the first poll), else 1.
This is the time of the last poll that fetched anything, not the newest event: a parked car can send no
new events for hours while the collector is healthy."""

import argparse
import sqlite3
import sys
import time

import httpx

from . import config

TIMEOUT = 20


def age_seconds(db: sqlite3.Connection, now: float | None = None) -> int | None:
    row = db.execute("SELECT last_ok FROM poll_status WHERE id = 1").fetchone()
    return None if row is None else max(0, int((time.time() if now is None else now) - row[0]))


def notify(title: str, message: str, url: str | None = None, http: httpx.Client | None = None) -> None:
    """Print to stderr and, when ALERTS_NOTIFY_URL / [alerts] notify_url (or `url`) is set, POST ntfy-style. Never pass DB data."""
    print(f"{title}: {message}", file=sys.stderr, flush=True)
    target = (config.load()["alerts"]["notify_url"] or "") if url is None else url
    if not target:
        return
    try:
        if http is not None:
            http.post(target, content=message, headers={"Title": title}, timeout=TIMEOUT)
        else:
            httpx.post(target, content=message, headers={"Title": title}, timeout=TIMEOUT)
    except httpx.HTTPError:
        pass


def ping_heartbeat(url: str | None, suffix: str = "", http: httpx.Client | None = None) -> None:
    """GET a Healthchecks.io-style ping URL (with optional `/fail` suffix)."""
    if not url:
        return
    target = url.rstrip("/") + suffix
    try:
        if http is not None:
            http.get(target, timeout=TIMEOUT)
        else:
            httpx.get(target, timeout=TIMEOUT)
    except httpx.HTTPError:
        pass


def check_and_notify(
    db: sqlite3.Connection,
    cfg: config.Config,
    was_stale: bool = False,
    heartbeat_url: str | None = None,
    notify_url: str | None = None,
    now: float | None = None,
    http: httpx.Client | None = None,
) -> bool:
    """Check poll freshness, ping ALERTS_HEARTBEAT_URL / [alerts] heartbeat_url, and notify on stale/recovery transitions.

    Returns the new `stale` boolean state. Before the first successful poll, does nothing."""
    alerts = cfg.get("alerts", {})
    hb = (alerts.get("heartbeat_url") or "") if heartbeat_url is None else heartbeat_url
    n_url = (alerts.get("notify_url") or "") if notify_url is None else notify_url
    age = age_seconds(db, now=now)
    if age is None:
        return was_stale

    limit_h = cfg["alerts"]["stale_hours"]
    if age > limit_h * 3600:
        ping_heartbeat(hb, "/fail", http=http)
        if not was_stale:
            notify(
                "Polestar data is stale",
                f"no data from the Polestar API for {age // 3600} h (limit {limit_h} h)",
                url=n_url,
                http=http,
            )
        return True

    ping_heartbeat(hb, "", http=http)
    if was_stale:
        notify("Polestar data is flowing again", "the collector is polling normally", url=n_url, http=http)
    return False


def main() -> None:
    from . import collect

    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="exit 0 if healthy or before first poll, else 1")
    args = ap.parse_args()

    cfg = config.load()
    age = age_seconds(collect.connect(collect.db_path(cfg)))
    if args.check:
        if age is None:
            sys.exit(0)
        limit_h = cfg["alerts"]["stale_hours"]
        sys.exit(0 if age <= limit_h * 3600 else 1)
    print("none" if age is None else age)


if __name__ == "__main__":
    main()
