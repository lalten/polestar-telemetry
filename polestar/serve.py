"""Start the dashboard: `python -m polestar.serve [streamlit options]`.

Writes the OIDC settings (`AUTH_*` env vars or `[auth]` in config.toml) to a private temporary Streamlit
secrets file, runs `streamlit run app.py --secrets.files=<that file>`, and deletes the file on exit. Passing
the file explicitly also stops Streamlit from picking up any stray `.streamlit/secrets.toml`."""

import contextlib
import os
import signal
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import FrameType
from typing import Never

from dotenv import load_dotenv

from . import auth

APP_PATH = Path(__file__).resolve().parent.parent / "app.py"


def build_command(
    secrets_path: str, argv: Sequence[str] | None = None, app_path: str | Path | None = None
) -> list[str]:
    return [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(app_path or APP_PATH),
        f"--secrets.files={secrets_path}",
        *(argv or ()),
    ]


def run(argv: Sequence[str] | None = None, app_path: str | Path | None = None) -> int:
    load_dotenv()
    secrets_path = auth.write_streamlit_secrets()
    previous = {}
    try:
        proc = subprocess.Popen(build_command(secrets_path, argv=argv, app_path=app_path))

        def forward(signum: int, _frame: FrameType | None) -> None:
            if proc.poll() is None:
                proc.send_signal(signum)

        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, forward)
        try:
            proc.wait()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        return proc.returncode
    finally:
        with contextlib.suppress(OSError):
            os.unlink(secrets_path)


def main() -> Never:
    raise SystemExit(run(sys.argv[1:]))


if __name__ == "__main__":
    main()
