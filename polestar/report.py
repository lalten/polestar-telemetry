"""Weekly, monthly, quarterly and yearly "hot takes" written by an LLM API provider configured via an API key
in `.env` (Anthropic, OpenAI, Google Gemini, Mistral or xAI, plus an optional `base_url` override). A report is
keyed by its period id (2026-W47, 2026-11, 2026-Q4, 2026; see stats.py).

Typical flows:
  local:     python -m polestar.report --generate [--period ID]   (reads API key from .env / environment)
  scheduled: polestar.collect runs maybe_run_scheduled() daily at REPORT_SCHEDULE / [report] schedule (or web UI override)
  manual:    admin-gated Report tab in the dashboard, or python -m polestar.report --generate --period ID."""
import argparse
import datetime as dt
import json
import os
import sys
import threading
import time
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv

from . import config, stats
from .collect import DB_PATH, connect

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
ADJ = {"week": "weekly", "month": "monthly", "quarter": "quarterly", "year": "yearly"}
TREND = " Use by_month to point out the trend across the months."

ANTHROPIC_VERSION = "2023-06-01"
RUN_LOCK = threading.Lock()
PROVIDERS = {
    "anthropic": {
        "env": ("ANTHROPIC_API_KEY",),
        "default_model": "claude-sonnet-5-5",
        "url": "https://api.anthropic.com/v1/messages",
        "format": "anthropic",
    },
    "openai": {
        "env": ("OPENAI_API_KEY",),
        "default_model": "gpt-6.2-sol",
        "url": "https://api.openai.com/v1/chat/completions",
        "format": "openai",
    },
    "gemini": {
        "env": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        "default_model": "gemini-4-hydrogen",
        "url": "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        "format": "gemini",
    },
    "mistral": {
        "env": ("MISTRAL_API_KEY",),
        "default_model": "mistral-large-latest",
        "url": "https://api.mistral.ai/v1/chat/completions",
        "format": "openai",
    },
    "xai": {
        "env": ("XAI_API_KEY",),
        "default_model": "grok-4.7",
        "url": "https://api.x.ai/v1/chat/completions",
        "format": "openai",
    },
}


def build_prompt(period_stats):
    kind = period_stats.get("kind", "week")
    return PROMPT % {"adj": ADJ[kind], "unit": kind, "trend": TREND if "by_month" in period_stats else "",
                     "json": json.dumps(period_stats, indent=2)}


def has_data(period_stats):
    """The data gate: a period with no trips and no charge sessions gets no report."""
    return bool((period_stats.get("driving") or {}).get("trips") or (period_stats.get("charging") or {}).get("sessions"))


def exists(db, week):
    return db.execute("SELECT 1 FROM reports WHERE week = ?", (week,)).fetchone() is not None


def store(db, week, markdown, week_stats, model):
    db.execute(
        "INSERT OR REPLACE INTO reports (week, created_at, model, markdown, stats) VALUES (?,?,?,?,?)",
        (week, dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), model, markdown.strip(),
         json.dumps(week_stats)),
    )
    db.execute("DELETE FROM report_failures WHERE week = ?", (week,))     # a stored report ends the failure
    db.commit()


def record_failure(db, week, error):
    """Remember that the report for `week` could not be written (shown on the Report tab)."""
    stats.kind_of(week)
    db.execute("INSERT OR REPLACE INTO report_failures (week, failed_at, error) VALUES (?,?,?)",
               (week, dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), error.strip()[:300]))
    db.commit()


def _of_kind(pid, kind):
    try:
        actual = stats.kind_of(pid)
        return kind is None or actual == kind
    except ValueError:
        return False


def latest_failure(db, kind=None):
    """The newest failure (of `kind`, or any) whose period still has no report, as {week, failed_at, error}."""
    rows = db.execute("SELECT week, failed_at, error FROM report_failures "
                      "WHERE week NOT IN (SELECT week FROM reports) ORDER BY failed_at DESC").fetchall()
    row = next((r for r in rows if _of_kind(r[0], kind)), None)
    return dict(zip(("week", "failed_at", "error"), row)) if row else None


def list_reports(db, kind=None):
    """Stored reports (of `kind`, or all), newest period first. The `week` key holds the period id."""
    rows = db.execute("SELECT week, created_at, model FROM reports").fetchall()
    out = [{"week": w, "created_at": c, "model": m} for w, c, m in rows if _of_kind(w, kind)]
    return sorted(out, key=lambda r: stats.bounds(r["week"])[1], reverse=True)


def list_weeks(db):
    return list_reports(db, "week")


MAX_CATCHUP = {"week": 4, "month": 3, "quarter": 2, "year": 1}


def due(db, now):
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


def get(db, week):
    row = db.execute("SELECT week, created_at, model, markdown, stats FROM reports WHERE week = ?",
                     (week,)).fetchone()
    return dict(zip(("week", "created_at", "model", "markdown", "stats"), row)) if row else None


def _api_key(provider):
    for var in PROVIDERS[provider]["env"]:
        val = (os.environ.get(var) or "").strip()
        if val:
            return val
    return None


def resolve_provider(provider=None, model=None, base_url=None, cfg=None):
    """Return (provider, model, api_key, base_url) from arguments, config.toml and env vars."""
    load_dotenv()
    rcfg = (cfg if cfg is not None else config.load())["report"]
    provider = (provider or rcfg.get("provider") or "").strip().lower() or None
    if provider is None:
        found = [name for name in PROVIDERS if _api_key(name)]
        if not found:
            keys = ", ".join(spec["env"][0] for spec in PROVIDERS.values())
            raise RuntimeError(f"no report API key found; set one of {keys} in .env")
        if len(found) > 1:
            names = ", ".join(found)
            raise RuntimeError(f"multiple report API keys found ({names}); set [report] provider or --provider")
        provider = found[0]
    if provider not in PROVIDERS:
        names = ", ".join(PROVIDERS)
        raise RuntimeError(f"unknown report provider {provider!r}; expected one of: {names}")
    api_key = _api_key(provider)
    if not api_key:
        raise RuntimeError(f"{PROVIDERS[provider]['env'][0]} is not set for report provider {provider!r}")
    model = (model or rcfg.get("model") or PROVIDERS[provider]["default_model"]).strip()
    base_url = (base_url or rcfg.get("base_url") or "").strip() or None
    return provider, model, api_key, base_url


def _endpoint(spec, model, base_url):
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


def _build_request(spec, model, api_key, prompt, base_url):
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


def _extract_text(fmt, data):
    if fmt == "anthropic":
        return "".join(
            b.get("text", "") for b in (data.get("content") or [])
            if isinstance(b, dict) and b.get("type") == "text"
        )
    if fmt == "openai":
        choices = data.get("choices") or []
        content = (choices[0].get("message") or {}).get("content") if choices else ""
        if isinstance(content, list):
            return "".join(
                p.get("text", "") for p in content
                if isinstance(p, dict) and (p.get("type") == "text" or "text" in p)
            )
        return content if isinstance(content, str) else ""
    candidates = data.get("candidates") or []
    parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
    return "".join(
        p.get("text", "") for p in parts
        if isinstance(p, dict) and not p.get("thought")
    )


def _error_detail(response):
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


def call_llm(prompt, provider, model, api_key, base_url=None, timeout=120, retries=3, http=None):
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
    finally:
        if owned:
            client.close()


def generate(db, pid, model=None, force=False, provider=None, base_url=None, http=None):
    """Create and store the report for period `pid` via the configured API provider. Returns the markdown."""
    if exists(db, pid) and not force:
        return get(db, pid)["markdown"]
    prov, mod, api_key, url = resolve_provider(provider, model, base_url)
    period_stats = stats.summary(db, pid)
    markdown = call_llm(build_prompt(period_stats), prov, mod, api_key, base_url=url, http=http)
    store(db, pid, markdown, period_stats, f"{prov}/{mod}")
    return markdown


def has_api_key():
    """True if at least one LLM provider API key is set in the environment or `.env`."""
    load_dotenv()
    return any(_api_key(name) for name in PROVIDERS)


def effective_schedule(db, cfg=None):
    """Return {'enabled': bool, 'time': 'HH:MM', 'override': bool, 'last_run_date': str | None}."""
    cfg = cfg if cfg is not None else config.load()
    default_time = cfg["report"]["schedule"]
    row = db.execute(
        "SELECT enabled, run_time, last_run_date FROM report_schedule WHERE id = 1"
    ).fetchone()
    ov_enabled, ov_time, last_run = row if row else (None, None, None)
    override = ov_enabled is not None or ov_time is not None
    enabled = (default_time is not None) if ov_enabled is None else bool(ov_enabled)
    time_str = ov_time or default_time or config.REPORT_DEFAULTS["schedule"]
    return {"enabled": enabled, "time": time_str, "override": override, "last_run_date": last_run}


def set_schedule(db, enabled, run_time):
    """Store an admin schedule override while preserving `last_run_date`."""
    parsed = config.parse_schedule(run_time)
    if enabled and parsed is None:
        raise ValueError(f"invalid report schedule: {run_time!r}; expected HH:MM")
    ts = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    db.execute(
        "INSERT INTO report_schedule (id, enabled, run_time, updated_at) VALUES (1, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET enabled = excluded.enabled, run_time = excluded.run_time, "
        "updated_at = excluded.updated_at",
        (int(bool(enabled)), parsed, ts),
    )
    db.commit()


def clear_schedule(db):
    """Remove admin schedule overrides so config/env defaults apply again, preserving `last_run_date`."""
    db.execute(
        "UPDATE report_schedule SET enabled = NULL, run_time = NULL, updated_at = NULL WHERE id = 1"
    )
    db.commit()


def record_schedule_run(db, local_date):
    """Record the local calendar date of a scheduled check without touching overrides."""
    db.execute(
        "INSERT INTO report_schedule (id, last_run_date) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET last_run_date = excluded.last_run_date",
        (local_date.isoformat(),),
    )
    db.commit()


def maybe_run_scheduled(db, cfg=None, now=None, notify=None, http=None):
    """Run due reports at most once per local day at or after the scheduled time.

    Silently skips when reports are disabled, scheduling is off, or no LLM API key is set.
    Notifies (never with database data) on provider or generation errors."""
    cfg = cfg if cfg is not None else config.load()
    if not cfg["report"]["enabled"]:
        return None
    sched = effective_schedule(db, cfg)
    if not sched["enabled"]:
        return None
    now = now or dt.datetime.now(ZoneInfo(cfg["report"]["timezone"]))
    hh, mm = (int(x) for x in sched["time"].split(":"))
    if (now.hour, now.minute) < (hh, mm):
        return None
    if sched["last_run_date"] == now.date().isoformat():
        return None
    if not has_api_key():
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


def provider_status(cfg=None):
    """Return ('provider/model', None) if report generation is configured, else (None, reason)."""
    try:
        prov, mod, _, _ = resolve_provider(cfg=cfg)
    except RuntimeError as e:
        return None, str(e)
    return f"{prov}/{mod}", None


def run_period(db, pid, model=None, force=False, provider=None, base_url=None, http=None):
    """Generate period `pid`, enforcing the data gate and preserving existing reports on failure."""
    stats.kind_of(pid)
    had_existing = exists(db, pid)
    if had_existing and not force:
        return {"period": pid, "status": "skipped", "error": None, "preserved": True}
    period_stats = stats.summary(db, pid)
    if not has_data(period_stats):
        return {"period": pid, "status": "no_data",
                "error": f"No trips or charge sessions in {stats.label(pid)}.",
                "preserved": had_existing}
    try:
        prov, mod, api_key, url = resolve_provider(provider, model, base_url)
        markdown = call_llm(build_prompt(period_stats), prov, mod, api_key, base_url=url, http=http)
        store(db, pid, markdown, period_stats, f"{prov}/{mod}")
    except RuntimeError as e:
        record_failure(db, pid, str(e))
        return {"period": pid, "status": "failed", "error": str(e), "preserved": had_existing}
    return {"period": pid, "status": "generated", "error": None, "preserved": had_existing}


def run_due(db, now=None, model=None, provider=None, base_url=None, http=None):
    """Generate all due periods."""
    resolve_provider(provider, model, base_url)
    now = now or _now()
    results = []
    for pid in due(db, now):
        results.append(run_period(db, pid, model=model, force=False, provider=provider, base_url=base_url, http=http))
    return {"results": results}


def _now():
    return dt.datetime.now(ZoneInfo(config.load()["report"]["timezone"]))


def _default_week():
    return stats.last_full_week(_now())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true", help="verify report provider and API key configuration")
    g.add_argument("--week-id", action="store_true", help="print the last full ISO week id")
    g.add_argument("--due", action="store_true", help="print the ids of the last full week, month, quarter and year "
                                                      "that have no report yet, one per line")
    g.add_argument("--exists", metavar="ID", help="exit 0 if a report for period ID is stored, else 1")
    g.add_argument("--prompt", metavar="ID", help="print the prompt (stats included) for period ID")
    g.add_argument("--store", metavar="ID", help="store markdown read from stdin as period ID's report")
    g.add_argument("--failed", metavar="ID", help="record the failure reason read from stdin for period ID")
    g.add_argument("--generate", action="store_true", help="generate via the configured provider API")
    ap.add_argument("--period", "--week", dest="period", help="with --generate: period id (default: last full week)")
    ap.add_argument("--provider", help="provider name (anthropic, openai, gemini, mistral, xai; default: [report] provider or auto-detect)")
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

    db = connect(DB_PATH)

    if args.week_id:
        print(_default_week())
    elif args.due:
        print("\n".join(due(db, _now())))
    elif args.exists:
        sys.exit(0 if exists(db, args.exists) else 1)
    elif args.prompt:
        print(build_prompt(stats.summary(db, args.prompt)))
    elif args.failed:
        record_failure(db, args.failed, sys.stdin.read() or "unknown error")
        print(f"recorded failure for {args.failed}")
    elif args.store:
        markdown = sys.stdin.read()
        if not markdown.strip():
            sys.exit("empty report, nothing stored")
        store(db, args.store, markdown, stats.summary(db, args.store),
              args.model or config.load()["report"]["model"] or "unknown")
        print(f"stored {args.store}")
    else:
        pid = args.period or _default_week()
        try:
            generate(db, pid, args.model, args.force, args.provider)
        except RuntimeError as e:
            sys.exit(str(e))
        print(f"stored {pid}")


if __name__ == "__main__":
    main()
