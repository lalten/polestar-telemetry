"""Shared fixtures for Docker Compose E2E tests."""

import os
import socket
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_COMPOSE = REPO_ROOT / "docker-compose.yml"
E2E_COMPOSE = Path(__file__).resolve().parent / "docker-compose.e2e.yml"


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass(frozen=True)
class ComposeStack:
    project: str
    app_port: int
    mock_port: int
    env: dict[str, str]

    @property
    def app_url(self):
        return f"http://127.0.0.1:{self.app_port}"

    @property
    def mock_url(self):
        return f"http://127.0.0.1:{self.mock_port}"

    def compose(self, *args, check=True, text=True):
        cmd = [
            "docker",
            "compose",
            "-p",
            self.project,
            "-f",
            str(BASE_COMPOSE),
            "-f",
            str(E2E_COMPOSE),
            *args,
        ]
        return subprocess.run(cmd, env=self.env, capture_output=True, text=text, check=check)

    def exec(self, service, *args, check=True, text=True):
        return self.compose("exec", "-T", service, *args, check=check, text=text)


def _dump_diagnostics(stack):
    for label, args in (("docker compose ps", ("ps", "-a")), ("docker compose logs", ("logs", "--no-color"))):
        res = stack.compose(*args, check=False)
        print(f"\n=== {label} ===\n{res.stdout}\n{res.stderr}")


@pytest.fixture(scope="session")
def stack():
    project = f"polestar-e2e-{uuid.uuid4().hex[:8]}"
    app_port = _free_port()
    mock_port = _free_port()
    env = {
        **os.environ,
        "E2E_IMAGE": os.environ.get("E2E_IMAGE", "polestar-telemetry:ci"),
        "BIND_ADDR": "127.0.0.1",
        "PORT": str(app_port),
        "E2E_MOCK_PORT": str(mock_port),
        "POLESTAR_M2M_ENDPOINT": "http://mock:8080",
        "POLESTAR_APP_ID": "e2e-app",
        "POLESTAR_SECRET": "e2e-secret",
        "POLESTAR_ACCOUNT_ID": "e2e-account",
        "POLL_INTERVAL": "2",
        "POLL_INTERVAL_ACTIVE": "2",
        "ALERTS_HEARTBEAT_URL": "http://mock:8080/heartbeat",
        "ALERTS_NOTIFY_URL": "http://mock:8080/notify",
        "REPORT_PROVIDER": "openai",
        "REPORT_OPENAI_API_KEY": "e2e-llm-key",
        "REPORT_BASE_URL": "http://mock:8080/v1",
        "TIMEZONE": "UTC",
    }
    cs = ComposeStack(project=project, app_port=app_port, mock_port=mock_port, env=env)
    try:
        up = cs.compose("up", "-d", "--wait", "--wait-timeout", "90", check=False)
        if up.returncode != 0:
            _dump_diagnostics(cs)
            pytest.fail(f"docker compose up failed (rc={up.returncode}):\n{up.stdout}\n{up.stderr}")
        yield cs
    finally:
        cs.compose("down", "-v", "--remove-orphans", check=False)
