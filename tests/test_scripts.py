"""The host scripts, run against fake docker/podman, claude and curl: failures must be recorded and notified."""
import gzip
import os
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

FAKE_ENGINE = r"""#!/usr/bin/env bash
echo "$ENGINE_NAME $*" >> "$LOG"
[ "${COMPOSE_FAIL:-}" = 1 ] && exit 1
case "$*" in
  *polestar.backup\ --stdout*)
    [ "${BACKUP_FAIL:-}" = 1 ] && exit 1
    printf '%s' "FAKE_GZIP_SQLITE"
    ;;
  *--due*) printf '2026-W20\n2026-10\n' ;;
  *--ungraded*) echo "${UNGRADED:-}" ;;
  *--judge-prompt*) echo "JUDGE ${@: -1}" ;;
  *--store-grade*) echo "stdin: $(cat)" >> "$LOG" ;;
  *--exists*) exit 1 ;;
  *--prompt*) echo "PROMPT ${@: -1}" ;;
  *"python -c"*"enabled"*) [ "${REPORT_OFF:-}" = 1 ] && echo False || echo True ;;
  *"python -c"*"config"*) echo sonnet ;;
  *--failed*|*--store*) echo "stdin: $(cat)" >> "$LOG" ;;
esac
"""
FAKE_CLAUDE = r"""#!/usr/bin/env bash
in="$(cat)"
[ "${CLAUDE_FAIL:-}" = 1 ] && exit 1
[ -n "${CLAUDE_FAIL_ID:-}" ] && [[ "$in" == *"$CLAUDE_FAIL_ID"* ]] && exit 1
if [[ "$in" == JUDGE* ]]; then
  [ "${JUDGE_FAIL:-}" = 1 ] && exit 1
  echo '{"score": 7, "reason": "Sharp."}'; exit 0
fi
[ "${CLAUDE_EMPTY:-}" = 1 ] && exit 0
echo "## A week"
"""
FAKE_CURL = r"""#!/usr/bin/env bash
echo "curl $*" >> "$LOG"
"""


@pytest.fixture
def env(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (
        ("docker", f'ENGINE_NAME=docker\n{FAKE_ENGINE}'),
        ("podman", f'ENGINE_NAME=podman\n{FAKE_ENGINE}'),
        ("claude", FAKE_CLAUDE),
        ("curl", FAKE_CURL),
    ):
        (bindir / name).write_text(f"#!/usr/bin/env bash\n{body}" if not body.startswith("#!") else body)
        (bindir / name).chmod(stat.S_IRWXU)
    log = tmp_path / "calls.log"
    base = {"PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(tmp_path), "LOG": str(log), "CLAUDE_BIN": str(bindir / "claude")}

    def run(script, *args, **extra):
        r = subprocess.run(["bash", str(ROOT / "deploy" / script), *args], env={**base, **extra}, capture_output=True, text=True)
        return r, (log.read_text() if log.exists() else "")
    return run


def test_report_success_stores_and_does_not_notify(env):
    r, log = env("report.sh", NOTIFY_URL="https://ntfy.test/topic")
    assert r.returncode == 0
    assert "docker compose exec -T collector python" in log
    assert "--store 2026-W20" in log and "--store 2026-10" in log and "curl" not in log and "--failed" not in log


def test_report_supports_compose_override(env):
    r, log = env("report.sh", "2026-Q3", COMPOSE="podman compose", COLLECTOR_SERVICE="polestar-collector")
    assert r.returncode == 0
    assert "podman compose exec -T polestar-collector python" in log
    assert "--store 2026-Q3" in log


def test_each_stored_report_is_graded(env):
    r, log = env("report.sh")
    assert r.returncode == 0
    assert "--store-grade 2026-W20" in log and "--store-grade 2026-10" in log and '"score": 7' in log
    assert log.index("--store 2026-W20") < log.index("--store-grade 2026-W20")


def test_a_grading_failure_keeps_the_report_and_is_not_notified(env):
    r, log = env("report.sh", NOTIFY_URL="https://ntfy.test/topic", JUDGE_FAIL="1")
    assert r.returncode == 0 and "--store 2026-W20" in log and "--store-grade" not in log
    assert "could not grade 2026-W20" in r.stderr and "curl" not in log and "--failed" not in log


def test_ungraded_reports_are_graded_on_the_daily_run(env):
    r, log = env("report.sh", UNGRADED="2026-W18")
    assert r.returncode == 0 and "--store-grade 2026-W18" in log


def test_one_period_failing_does_not_stop_the_others(env):
    r, log = env("report.sh", NOTIFY_URL="https://ntfy.test/topic", CLAUDE_FAIL_ID="2026-W20")
    assert r.returncode == 1
    assert "--failed 2026-W20" in log and "--store 2026-10" in log and "--store 2026-W20" not in log


def test_a_given_period_id_runs_only_that_one(env):
    r, log = env("report.sh", "2026-Q3")
    assert r.returncode == 0 and "--store 2026-Q3" in log and "--due" not in log


def test_glob_and_space_ids_are_not_expanded(env):
    r, log = env("report.sh", "* ?")
    assert r.returncode == 0 and "--store * ? " in log and "app.py" not in log
    r, log = env("report.sh", UNGRADED="* ?")
    assert r.returncode == 0 and "--store-grade * ?" in log and "app.py" not in log


def test_disabled_integration_skips_claude_and_stays_quiet(env):
    r, log = env("report.sh", NOTIFY_URL="https://ntfy.test/topic", REPORT_OFF="1", CLAUDE_FAIL="1")
    assert r.returncode == 0 and "disabled" in r.stdout
    assert "--store" not in log and "--failed" not in log and "curl" not in log


def test_claude_failure_is_recorded_and_notified(env):
    r, log = env("report.sh", NOTIFY_URL="https://ntfy.test/topic", CLAUDE_FAIL="1")
    assert r.returncode == 1
    assert "--failed 2026-W20" in log and "failed while asking Claude" in log
    assert "curl" in log and "https://ntfy.test/topic" in log and "Title: Polestar report failed" in log
    assert "--store" not in log
    assert "failed while asking Claude" in r.stderr


def test_empty_answer_counts_as_a_failure(env):
    r, log = env("report.sh", CLAUDE_EMPTY="1")
    assert r.returncode == 1 and "(it was empty)" in log and "--store" not in log


def test_without_a_notify_url_the_failure_is_only_recorded(env):
    r, log = env("report.sh", CLAUDE_FAIL="1")
    assert r.returncode == 1 and "--failed 2026-W20" in log and "curl" not in log


def test_container_down_notifies_even_though_it_cannot_record(env):
    r, log = env("report.sh", NOTIFY_URL="https://ntfy.test/topic", COMPOSE_FAIL="1")
    assert r.returncode != 0
    assert "reading the config" in log and "curl" in log and "--failed" not in log


def test_a_notification_never_carries_database_content(env):
    r, log = env("report.sh", NOTIFY_URL="https://ntfy.test/topic", CLAUDE_FAIL="1")
    assert all("PROMPT" not in part for part in log.split("curl")[1:])


def test_backup_failure_cleans_temp_and_notifies(env, tmp_path):
    dest = tmp_path / "dest"
    r, log = env("backup.sh", str(dest), NOTIFY_URL="https://ntfy.test/topic", BACKUP_FAIL="1")
    assert r.returncode != 0
    assert log.count("Title: Polestar backup failed") == 1 and "https://ntfy.test/topic" in log
    assert list(dest.glob("*.tmp")) == [] and list(dest.glob("*.db.gz")) == []


def test_backup_streams_via_compose_handles_spaces_and_prunes(env, tmp_path):
    dest = tmp_path / "my backups"
    dest.mkdir()
    for i in (1, 2, 3):
        p = dest / f"telemetry-2020010{i}-0000.db.gz"
        p.write_bytes(gzip.compress(b"old"))
        os.utime(p, (1000 + i, 1000 + i))
    r, log = env("backup.sh", str(dest), KEEP="2")
    kept = sorted(p.name for p in dest.glob("telemetry-*.db.gz"))
    assert r.returncode == 0 and "(2 kept)" in r.stdout
    assert "docker compose exec -T collector python -m polestar.backup --stdout" in log
    assert len(kept) == 2 and kept[0] == "telemetry-20200103-0000.db.gz"
    assert list(dest.glob("*.tmp")) == []
