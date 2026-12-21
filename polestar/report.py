"""Weekly, monthly, quarterly and yearly "hot takes" written by an LLM API provider configured via
`REPORT_*_API_KEY` or `[report] *_api_key` (Anthropic, OpenAI, Google Gemini, Mistral or xAI, plus an
optional `base_url` override). A report is keyed by its period id (2026-W47, 2026-11, 2026-Q4, 2026;
see stats.py).

Typical flows:
  local:     python -m polestar.report --generate [--period ID]   (reads API key from .env / environment / config.toml)
  scheduled: polestar.collect runs maybe_run_scheduled() at 00:00 at the start of the configured cadence (default weekly)
  manual:    admin-gated Report tab in the dashboard, or python -m polestar.report --generate --period ID."""

import argparse
import datetime as dt
import json
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from typing import Any, Literal, NotRequired, TypedDict
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv

from . import collect, config, stats

DB_PATH: str | None = None  # optional override (primarily for tests)

Cadence = Literal["daily", "weekly", "monthly", "quarterly", "yearly"]
RunStatus = Literal["generated", "failed", "skipped", "no_data"]


class ReportInfo(TypedDict):
    week: str  # the period id, of any kind
    created_at: str
    model: str | None


class Report(ReportInfo):
    markdown: str
    stats: str  # the JSON summary the report was written from


class Failure(TypedDict):
    week: str
    failed_at: str
    error: str


class Schedule(TypedDict):
    enabled: bool
    cadence: Cadence
    last_run_date: str | None  # local YYYY-MM-DD


class RunResult(TypedDict):
    period: str
    status: RunStatus
    error: str | None
    preserved: bool  # an earlier report of the period is still stored


class Run(TypedDict):
    results: list[RunResult]
    error: NotRequired[str]


PROMPT = """You write the %(adj)s "hot takes" for the owner of a Polestar 2. Below is a JSON summary of \
the last %(unit)s's usage from their own telemetry tracker. All energy figures are estimates and there are no \
personal identifiers.

Write in English, as Markdown, with no preamble and no closing remarks:
- One headline as a level-2 heading that captures the %(unit)s.
- 3 to 5 bullets: one or two sentences each, opinionated and a little witty, backed by specific numbers \
from the data. Compare with the previous %(unit)s wherever it has data.%(trend)s
- One final line starting with "Worth watching:" (an anomaly, cost, charging habit, service due or air \
quality), or say nothing stands out.

Rules: use only numbers present in the JSON; never invent trips, places, activities or figures, and do \
not speculate about what the owner did or where the car was; when a value is null \
or a count is zero, say the data is missing instead of guessing; mention that figures are estimated only \
when it matters to a conclusion; money is in euros and distance in km. If the week has almost no data, \
say so in one sentence and give the single most interesting fact available.

JSON:
%(json)s
"""
ADJ: dict[stats.Kind, str] = {"week": "weekly", "month": "monthly", "quarter": "quarterly", "year": "yearly"}
TREND = " Use by_month to point out the trend across the months."

ANTHROPIC_VERSION = "2023-06-01"
RUN_LOCK = threading.Lock()
PROVIDERS = {
    "anthropic": {
        "env": "REPORT_ANTHROPIC_API_KEY",
        "key": "anthropic_api_key",
        "default_model": "claude-sonnet-5-5",
        "url": "https://api.anthropic.com/v1/messages",
        "format": "anthropic",
    },
    "openai": {
        "env": "REPORT_OPENAI_API_KEY",
        "key": "openai_api_key",
        "default_model": "gpt-6.2-sol",
        "url": "https://api.openai.com/v1/chat/completions",
        "format": "openai",
    },
    "gemini": {
        "env": "REPORT_GEMINI_API_KEY",
        "key": "gemini_api_key",
        "default_model": "gemini-4-hydrogen",
        "url": "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        "format": "gemini",
    },
    "mistral": {
        "env": "REPORT_MISTRAL_API_KEY",
        "key": "mistral_api_key",
        "default_model": "mistral-large-latest",
        "url": "https://api.mistral.ai/v1/chat/completions",
        "format": "openai",
    },
    "xai": {
        "env": "REPORT_XAI_API_KEY",
        "key": "xai_api_key",
        "default_model": "grok-4.7",
        "url": "https://api.x.ai/v1/chat/completions",
        "format": "openai",
    },
}


def build_prompt(period_stats: dict[str, Any]) -> str:
    kind = period_stats.get("kind", "week")
    return PROMPT % {
        "adj": ADJ[kind],
        "unit": kind,
        "trend": TREND if "by_month" in period_stats else "",
        "json": json.dumps(period_stats, indent=2),
    }


def has_data(period_stats: dict[str, Any]) -> bool:
    """The data gate: a period with no trips and no charge sessions gets no report."""
    return bool(
        (period_stats.get("driving") or {}).get("trips") or (period_stats.get("charging") or {}).get("sessions")
    )


def exists(db: sqlite3.Connection, week: str) -> bool:
    return db.execute("SELECT 1 FROM reports WHERE week = ?", (week,)).fetchone() is not None


def store(db: sqlite3.Connection, week: str, markdown: str, week_stats: dict[str, Any], model: str) -> None:
    db.execute(
        "INSERT OR REPLACE INTO reports (week, created_at, model, markdown, stats) VALUES (?,?,?,?,?)",
        (
            week,
            dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            model,
            markdown.strip(),
            json.dumps(week_stats),
        ),
    )
    db.execute("DELETE FROM report_failures WHERE week = ?", (week,))  # a stored report ends the failure
    db.commit()


def record_failure(db: sqlite3.Connection, week: str, error: str) -> None:
    """Remember that the report for `week` could not be written (shown on the Report tab)."""
    stats.kind_of(week)
    db.execute(
        "INSERT OR REPLACE INTO report_failures (week, failed_at, error) VALUES (?,?,?)",
        (week, dt.datetime.now(dt.UTC).isoformat(timespec="seconds"), error.strip()[:300]),
    )
    db.commit()


def _of_kind(pid: str, kind: stats.Kind | None) -> bool:
    try:
        actual = stats.kind_of(pid)
        return kind is None or actual == kind
    except ValueError:
        return False


def latest_failure(db: sqlite3.Connection, kind: stats.Kind | None = None) -> Failure | None:
    """The newest failure (of `kind`, or any) whose period still has no report, as {week, failed_at, error}."""
    rows = db.execute(
        "SELECT week, failed_at, error FROM report_failures "
        "WHERE week NOT IN (SELECT week FROM reports) ORDER BY failed_at DESC"
    ).fetchall()
    row = next((r for r in rows if _of_kind(r[0], kind)), None)
    return {"week": row[0], "failed_at": row[1], "error": row[2]} if row else None


def list_reports(db: sqlite3.Connection, kind: stats.Kind | None = None) -> list[ReportInfo]:
    """Stored reports (of `kind`, or all), newest period first. The `week` key holds the period id."""
    rows = db.execute("SELECT week, created_at, model FROM reports").fetchall()
    out: list[ReportInfo] = [{"week": w, "created_at": c, "model": m} for w, c, m in rows if _of_kind(w, kind)]
    return sorted(out, key=lambda r: stats.bounds(r["week"])[1], reverse=True)


def list_weeks(db: sqlite3.Connection) -> list[ReportInfo]:
    return list_reports(db, "week")


MAX_CATCHUP = {"week": 4, "month": 3, "quarter": 2, "year": 1}


def due(db: sqlite3.Connection, now: dt.datetime) -> list[str]:
    """Ids of ended periods due for a report (last full, missed since the newest stored up to MAX_CATCHUP,
    and failed) that have no report yet and have data."""
    candidates = []
    for k in stats.KINDS:
        latest = p = stats.last_full(k, now)
        if stored := list_reports(db, k):
            newest = stats.bounds(stored[0]["week"])[1]
            missed = []
            for _ in range(MAX_CATCHUP[k]):
                if stats.bounds(p)[1] <= newest:
                    break
                missed.append(p)
                p = stats.previous(p)
            candidates.extend(reversed(missed))
        candidates.append(latest)
    today = now.date()
    for (pid,) in db.execute("SELECT week FROM report_failures ORDER BY failed_at"):
        if _of_kind(pid, None) and stats.bounds(pid)[2] <= today:
            candidates.append(pid)
    return [pid for pid in dict.fromkeys(candidates) if not exists(db, pid) and has_data(stats.summary(db, pid))]


def get(db: sqlite3.Connection, week: str) -> Report | None:
    row = db.execute("SELECT week, created_at, model, markdown, stats FROM reports WHERE week = ?", (week,)).fetchone()
    if row is None:
        return None
    return {"week": row[0], "created_at": row[1], "model": row[2], "markdown": row[3], "stats": row[4]}


def _api_key(provider: str, rcfg: dict[str, Any]) -> str | None:
    val = (rcfg.get(PROVIDERS[provider]["key"]) or "").strip()
    return val or None


def resolve_provider(
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    cfg: config.Config | None = None,
) -> tuple[str, str, str, str | None]:
    """Return (provider, model, api_key, base_url) from arguments, env vars and config.toml."""
    load_dotenv()
    rcfg = (cfg if cfg is not None else config.load())["report"]
    provider = (provider or rcfg.get("provider") or "").strip().lower() or None
    if provider is None:
        found = [name for name in PROVIDERS if _api_key(name, rcfg)]
        if not found:
            keys = ", ".join(spec["env"] for spec in PROVIDERS.values())
            raise RuntimeError(f"no report API key found; set one of {keys} (or [report] *_api_key in config.toml)")
        if len(found) > 1:
            names = ", ".join(found)
            raise RuntimeError(f"multiple report API keys found ({names}); set [report] provider or --provider")
        provider = found[0]
    if provider not in PROVIDERS:
        names = ", ".join(PROVIDERS)
        raise RuntimeError(f"unknown report provider {provider!r}; expected one of: {names}")
    api_key = _api_key(provider, rcfg)
    if not api_key:
        spec = PROVIDERS[provider]
        raise RuntimeError(
            f"{spec['env']} is not set for report provider {provider!r} (or set [report] {spec['key']} in config.toml)"
        )
    model = (model or rcfg.get("model") or PROVIDERS[provider]["default_model"]).strip()
    base_url = (base_url or rcfg.get("base_url") or "").strip() or None
    return provider, model, api_key, base_url


def _endpoint(spec: dict[str, str], model: str, base_url: str | None) -> str:
    fmt = spec["format"]
    if fmt == "anthropic":
        if not base_url:
            return spec["url"]
        base = base_url.rstrip("/")
        if base.endswith("/messages"):
            return base
        return f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
    if fmt == "openai":
        if not base_url:
            return spec["url"]
        base = base_url.rstrip("/")
        return base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    clean_model = model.removeprefix("models/")
    if not base_url:
        return spec["url"].format(model=clean_model)
    if ":generateContent" in base_url:
        return base_url
    return f"{base_url.rstrip('/')}/models/{clean_model}:generateContent"


def _build_request(
    spec: dict[str, str], model: str, api_key: str, prompt: str, base_url: str | None
) -> tuple[str, dict[str, str], dict[str, Any]]:
    fmt = spec["format"]
    url = _endpoint(spec, model, base_url)
    if fmt == "anthropic":
        headers = {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}
        body = {"model": model, "max_tokens": 2048, "messages": [{"role": "user", "content": prompt}]}
    elif fmt == "openai":
        headers = {"Authorization": f"Bearer {api_key}", "content-type": "application/json"}
        body = {"model": model, "messages": [{"role": "user", "content": prompt}]}
    else:
        headers = {"x-goog-api-key": api_key, "content-type": "application/json"}
        body = {"contents": [{"parts": [{"text": prompt}]}]}
    return url, headers, body


def _extract_text(fmt: str, data: dict[str, Any]) -> str:
    if fmt == "anthropic":
        return "".join(
            b.get("text", "") for b in (data.get("content") or []) if isinstance(b, dict) and b.get("type") == "text"
        )
    if fmt == "openai":
        choices = data.get("choices") or []
        content = (choices[0].get("message") or {}).get("content") if choices else ""
        if isinstance(content, list):
            return "".join(
                p.get("text", "") for p in content if isinstance(p, dict) and (p.get("type") == "text" or "text" in p)
            )
        return content if isinstance(content, str) else ""
    candidates = data.get("candidates") or []
    parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
    return "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))


def _error_detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])[:200]
        for key in ("error", "message", "detail"):
            if body.get(key):
                return str(body[key])[:200]
    return response.text.strip()[:200]


def call_llm(
    prompt: str,
    provider: str,
    model: str,
    api_key: str,
    base_url: str | None = None,
    timeout: float = 120,
    retries: int = 3,
    http: httpx.Client | None = None,
) -> str:
    """Send a single text prompt to the configured LLM provider API and return the text response."""
    spec = PROVIDERS[provider]
    url, headers, body = _build_request(spec, model, api_key, prompt, base_url)
    owned = http is None
    client = httpx.Client(timeout=timeout) if owned else http
    try:
        for attempt in range(retries):
            try:
                r = client.post(url, headers=headers, json=body)
            except httpx.HTTPError as e:
                raise RuntimeError(f"{provider} API request failed: {e}") from e
            if r.status_code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                wait = r.headers.get("Retry-After", "")
                time.sleep(min(int(wait), 60) if wait.isdigit() else 2**attempt)
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"{provider} API returned HTTP {r.status_code}: {_error_detail(r)}")
            try:
                data = r.json()
            except ValueError as e:
                raise RuntimeError(f"{provider} API returned invalid JSON") from e
            text = _extract_text(spec["format"], data).strip()
            if not text:
                raise RuntimeError(f"{provider} API returned an empty response")
            return text
        raise RuntimeError(f"{provider} API was not called: retries must be at least 1")
    finally:
        if owned:
            client.close()


def generate(
    db: sqlite3.Connection,
    pid: str,
    model: str | None = None,
    force: bool = False,
    provider: str | None = None,
    base_url: str | None = None,
    http: httpx.Client | None = None,
) -> str:
    """Create and store the report for period `pid` via the configured API provider. Returns the markdown."""
    if not force and (existing := get(db, pid)):
        return existing["markdown"]
    prov, mod, api_key, url = resolve_provider(provider, model, base_url)
    period_stats = stats.summary(db, pid)
    markdown = call_llm(build_prompt(period_stats), prov, mod, api_key, base_url=url, http=http)
    store(db, pid, markdown, period_stats, f"{prov}/{mod}")
    return markdown


def has_api_key(cfg: config.Config | None = None) -> bool:
    """True if at least one LLM provider API key is set in the environment, `.env`, or `config.toml`."""
    load_dotenv()
    rcfg = (cfg if cfg is not None else config.load())["report"]
    return any(_api_key(name, rcfg) for name in PROVIDERS)


SCHEDULE_CADENCES: tuple[Cadence, ...] = ("daily", "weekly", "monthly", "quarterly", "yearly")
DEFAULT_SCHEDULE_CADENCE: Cadence = "weekly"
SCHEDULE_DESC = {
    "daily": "Daily at 00:00",
    "weekly": "Weekly · Mondays at 00:00",
    "monthly": "Monthly · 1st of each month at 00:00",
    "quarterly": "Quarterly · 1st of each quarter at 00:00",
    "yearly": "Yearly · 1 Jan at 00:00",
}
SCHEDULE_WHEN = {
    "daily": "daily at 00:00",
    "weekly": "every Monday at 00:00",
    "monthly": "on the 1st of each month at 00:00",
    "quarterly": "on the 1st of each quarter at 00:00",
    "yearly": "on 1 Jan at 00:00",
}
_CADENCE_TO_KIND: dict[Cadence, stats.Kind] = {
    "weekly": "week",
    "monthly": "month",
    "quarterly": "quarter",
    "yearly": "year",
}


def _parse_cadence(val: object) -> Cadence:
    """Parse a report schedule cadence (daily/weekly/monthly/quarterly/yearly)."""
    if isinstance(val, str):
        norm = val.strip().lower()
        if norm in SCHEDULE_CADENCES:
            return norm
    raise ValueError(f"invalid report schedule: {val!r}; expected one of {', '.join(SCHEDULE_CADENCES)}")


def schedule_interval_start(cadence: Cadence, day: dt.date) -> dt.date:
    """Local start date of the schedule interval containing `day`."""
    if cadence == "daily":
        return day
    return stats.bounds(stats.period_id(_CADENCE_TO_KIND[cadence], day))[1]


def next_schedule_on_or_after(cadence: Cadence, day: dt.date) -> dt.date:
    """Earliest local date on or after `day` when `cadence` runs."""
    if cadence == "daily":
        return day
    _, start, end = stats.bounds(stats.period_id(_CADENCE_TO_KIND[cadence], day))
    return start if start == day else end


def effective_schedule(db: sqlite3.Connection) -> Schedule:
    row = db.execute("SELECT enabled, cadence, last_run_date FROM report_schedule WHERE id = 1").fetchone()
    enabled_val, cadence_val, last_run = row if row else (None, None, None)
    enabled = True if enabled_val is None else bool(enabled_val)
    cadence = cadence_val if cadence_val in SCHEDULE_CADENCES else DEFAULT_SCHEDULE_CADENCE
    return {"enabled": enabled, "cadence": cadence, "last_run_date": last_run}


def set_schedule(db: sqlite3.Connection, enabled: bool, cadence: str) -> None:
    """Store the automatic report schedule cadence while preserving `last_run_date`."""
    parsed = _parse_cadence(cadence)
    ts = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    db.execute(
        "INSERT INTO report_schedule (id, enabled, cadence, updated_at) VALUES (1, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET enabled = excluded.enabled, cadence = excluded.cadence, "
        "updated_at = excluded.updated_at",
        (int(bool(enabled)), parsed, ts),
    )
    db.commit()


def record_schedule_run(db: sqlite3.Connection, local_date: dt.date) -> None:
    """Record the local calendar date of a scheduled check without touching schedule settings."""
    db.execute(
        "INSERT INTO report_schedule (id, last_run_date) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET last_run_date = excluded.last_run_date",
        (local_date.isoformat(),),
    )
    db.commit()


def maybe_run_scheduled(
    db: sqlite3.Connection,
    cfg: config.Config | None = None,
    now: dt.datetime | None = None,
    notify: Callable[[str, str], None] | None = None,
    http: httpx.Client | None = None,
) -> Run | None:
    """Run due reports at most once per scheduled interval, starting at 00:00 local time.

    Silently skips when reports are disabled, scheduling is off, or no LLM API key is set.
    Notifies (never with database data) on provider or generation errors."""
    cfg = cfg if cfg is not None else config.load()
    if not cfg["report"]["enabled"]:
        return None
    sched = effective_schedule(db)
    if not sched["enabled"]:
        return None
    now = now or dt.datetime.now(ZoneInfo(cfg["report"]["timezone"]))
    interval_start = schedule_interval_start(sched["cadence"], now.date())
    if sched["last_run_date"] and sched["last_run_date"] >= interval_start.isoformat():
        return None
    if not has_api_key(cfg=cfg):
        return None
    record_schedule_run(db, now.date())
    try:
        resolve_provider(cfg=cfg)
    except RuntimeError as e:
        if notify:
            notify("Polestar report failed", str(e))
        return {"results": [], "error": str(e)}
    out = run_due(db, now=now, http=http)
    for r in out["results"]:
        if r["status"] == "failed" and notify:
            notify("Polestar report failed", f"{r['period']}: {r['error']}")
    return out


def provider_status(cfg: config.Config | None = None) -> tuple[str | None, str | None]:
    """Return ('provider/model', None) if report generation is configured, else (None, reason)."""
    try:
        prov, mod, _, _ = resolve_provider(cfg=cfg)
    except RuntimeError as e:
        return None, str(e)
    return f"{prov}/{mod}", None


def run_period(
    db: sqlite3.Connection,
    pid: str,
    model: str | None = None,
    force: bool = False,
    provider: str | None = None,
    base_url: str | None = None,
    http: httpx.Client | None = None,
) -> RunResult:
    """Generate period `pid`, enforcing the data gate and preserving existing reports on failure."""
    stats.kind_of(pid)
    had_existing = exists(db, pid)
    if had_existing and not force:
        return {"period": pid, "status": "skipped", "error": None, "preserved": True}
    period_stats = stats.summary(db, pid)
    if not has_data(period_stats):
        return {
            "period": pid,
            "status": "no_data",
            "error": f"No trips or charge sessions in {stats.label(pid)}.",
            "preserved": had_existing,
        }
    try:
        prov, mod, api_key, url = resolve_provider(provider, model, base_url)
        markdown = call_llm(build_prompt(period_stats), prov, mod, api_key, base_url=url, http=http)
        store(db, pid, markdown, period_stats, f"{prov}/{mod}")
    except RuntimeError as e:
        record_failure(db, pid, str(e))
        return {"period": pid, "status": "failed", "error": str(e), "preserved": had_existing}
    return {"period": pid, "status": "generated", "error": None, "preserved": had_existing}


def run_due(
    db: sqlite3.Connection,
    now: dt.datetime | None = None,
    model: str | None = None,
    provider: str | None = None,
    base_url: str | None = None,
    http: httpx.Client | None = None,
) -> Run:
    """Generate all due periods."""
    resolve_provider(provider, model, base_url)
    now = now or _now()
    results = []
    for pid in due(db, now):
        results.append(run_period(db, pid, model=model, force=False, provider=provider, base_url=base_url, http=http))
    return {"results": results}


def _now() -> dt.datetime:
    return dt.datetime.now(ZoneInfo(config.load()["report"]["timezone"]))


def _default_week() -> str:
    return stats.last_full_week(_now())


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true", help="verify report provider and API key configuration")
    g.add_argument(
        "--due",
        action="store_true",
        help="print the ids of the last full week, month, quarter and year that have no report yet, one per line",
    )
    g.add_argument("--generate", action="store_true", help="generate via the configured provider API")
    ap.add_argument("--period", "--week", dest="period", help="with --generate: period id (default: last full week)")
    ap.add_argument(
        "--provider",
        help="provider name (anthropic, openai, gemini, mistral, xai; default: [report] provider or auto-detect)",
    )
    ap.add_argument("--model", help="model id (default: [report] model in config.toml or provider default)")
    ap.add_argument("--force", action="store_true", help="with --generate: replace an existing report")
    args = ap.parse_args()

    if args.check:
        try:
            prov, mod, _, _ = resolve_provider(args.provider, args.model)
        except RuntimeError as e:
            sys.exit(str(e))
        print(f"{prov}/{mod}")
        return

    db = collect.connect(DB_PATH or collect.db_path())

    if args.due:
        print("\n".join(due(db, _now())))
    else:
        pid = args.period or _default_week()
        try:
            generate(db, pid, args.model, args.force, args.provider)
        except RuntimeError as e:
            sys.exit(str(e))
        print(f"stored {pid}")


if __name__ == "__main__":
    main()
