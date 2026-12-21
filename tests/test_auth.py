from pathlib import Path
from typing import Never

import pytest

from polestar import auth, collect, stats


@pytest.fixture
def db_path(tmp_path: Path) -> str:
    path = str(tmp_path / "telemetry.db")
    with collect.connect(path):
        pass
    return path


def test_normalize_and_validate_email() -> None:
    assert auth.normalize_email("  Alice@Example.COM ") == "alice@example.com"
    assert auth.validate_email("  Alice@Example.COM ") == "alice@example.com"
    for bad in (
        "",
        "   ",
        "alice",
        "alice@",
        "@example.com",
        "a@b@c.com",
        "alice@localhost",
        "a@.example.com",
        "a@example.com.",
        "a b@example.com",
        "a" * 245 + "@example.com",
    ):
        with pytest.raises(ValueError):
            auth.validate_email(bad)


def test_user_email_checks_login_and_email_verified() -> None:
    assert auth.user_email({}) is None
    assert auth.user_email({"is_logged_in": False, "email": "a@example.com"}) is None
    assert auth.user_email({"is_logged_in": True}) is None
    assert auth.user_email({"is_logged_in": True, "email": "  "}) is None
    assert auth.user_email({"is_logged_in": True, "email": "a@example.com", "email_verified": False}) is None
    assert (
        auth.user_email({"is_logged_in": True, "email": "Alice@Example.COM", "email_verified": True})
        == "alice@example.com"
    )
    # Synology SSO Server omits email_verified
    assert auth.user_email({"is_logged_in": True, "email": "Alice@Example.COM"}) == "alice@example.com"


def test_display_name_fallback_order() -> None:
    assert auth.display_name({"is_logged_in": False, "name": "Alice"}) == ""
    assert (
        auth.display_name(
            {
                "is_logged_in": True,
                "name": "Alice",
                "preferred_username": "ali",
                "username": "u",
                "email": "a@b.co",
                "sub": "1",
            }
        )
        == "Alice"
    )
    assert (
        auth.display_name(
            {"is_logged_in": True, "preferred_username": "ali", "username": "u", "email": "a@b.co", "sub": "1"}
        )
        == "ali"
    )
    assert auth.display_name({"is_logged_in": True, "username": "u", "email": "a@b.co", "sub": "1"}) == "u"
    assert auth.display_name({"is_logged_in": True, "email": "a@b.co", "sub": "1"}) == "a@b.co"
    assert auth.display_name({"is_logged_in": True, "sub": "1"}) == "1"


def test_users_crud_and_role_update_preserves_added_at(db_path: str) -> None:
    cfg = {"auth": {"admins": ["owner@example.com"]}}
    with collect.connect(db_path) as db:
        assert auth.upsert_user(db, " Bob@Example.com ", is_admin=False, cfg=cfg) == "bob@example.com"
        assert auth.upsert_user(db, "alice@example.com", is_admin=True, cfg=cfg) == "alice@example.com"
        first = auth.get_user(db, "BOB@example.com")
        assert first is not None and first["is_admin"] is False
        auth.upsert_user(db, "bob@example.com", is_admin=True, cfg=cfg)
        updated = auth.get_user(db, "bob@example.com")
        assert updated is not None and updated["is_admin"] is True and updated["added_at"] == first["added_at"]
        assert [u["email"] for u in auth.list_users(db)] == ["alice@example.com", "bob@example.com"]
        auth.upsert_user(db, "bob@example.com", is_admin=False, cfg=cfg)
        assert [u["email"] for u in auth.list_users(db)] == ["alice@example.com", "bob@example.com"]
        auth.remove_user(db, "BOB@example.com", cfg=cfg)
        assert auth.get_user(db, "bob@example.com") is None


def test_bootstrap_and_self_guardrails(db_path: str) -> None:
    cfg = {"auth": {"admins": ["owner@example.com"]}}
    with collect.connect(db_path) as db:
        with pytest.raises(ValueError, match="bootstrap admin"):
            auth.upsert_user(db, "OWNER@example.com", is_admin=True, cfg=cfg)
        with pytest.raises(ValueError, match="Bootstrap admins"):
            auth.remove_user(db, "owner@example.com", cfg=cfg)
        auth.upsert_user(db, "admin2@example.com", is_admin=True, cfg=cfg)
        with pytest.raises(ValueError, match="own admin"):
            auth.upsert_user(db, "admin2@example.com", is_admin=False, actor_email="ADMIN2@example.com", cfg=cfg)
        with pytest.raises(ValueError, match="own account"):
            auth.remove_user(db, "admin2@example.com", actor_email="admin2@example.com", cfg=cfg)
        # No-op role save on self still works
        assert (
            auth.upsert_user(db, "admin2@example.com", is_admin=True, actor_email="admin2@example.com", cfg=cfg)
            == "admin2@example.com"
        )


def test_can_view_and_can_edit_unconfigured_fails_closed(db_path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "configured", lambda: False)
    owner = {"is_logged_in": True, "email": "owner@example.com", "email_verified": True}
    cfg = {"auth": {"admins": ["owner@example.com"]}}
    assert auth.current_role(db_path, user=owner, cfg=cfg) is None
    assert auth.can_view(db_path, user=owner, cfg=cfg) is False
    assert auth.can_edit(db_path, user=owner, cfg=cfg) is False


def test_can_view_and_can_edit_configured(db_path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "configured", lambda: True)
    cfg = {"auth": {"admins": ["owner@example.com"]}}
    missing = str(tmp_path / "does-not-exist.db")

    owner = {"is_logged_in": True, "email": "owner@example.com", "email_verified": True}
    stranger = {"is_logged_in": True, "email": "stranger@example.com", "email_verified": True}
    viewer = {"is_logged_in": True, "email": "viewer@example.com", "email_verified": True}
    co_admin = {"is_logged_in": True, "email": "coadmin@example.com", "email_verified": True}
    unverified = {"is_logged_in": True, "email": "owner@example.com", "email_verified": False}

    # Bootstrap admin works even without a DB file
    assert auth.can_view(missing, user=owner, cfg=cfg) is True
    assert auth.can_edit(missing, user=owner, cfg=cfg) is True
    assert auth.can_view(missing, user=stranger, cfg=cfg) is False
    assert not (tmp_path / "does-not-exist.db").exists()

    assert auth.can_view(db_path, user=unverified, cfg=cfg) is False
    assert auth.can_edit(db_path, user=unverified, cfg=cfg) is False

    with collect.connect(db_path) as db:
        auth.upsert_user(db, "viewer@example.com", is_admin=False, cfg=cfg)
        auth.upsert_user(db, "coadmin@example.com", is_admin=True, cfg=cfg)
    assert auth.current_role(db_path, user=owner, cfg=cfg) == "admin"
    assert auth.current_role(db_path, user=viewer, cfg=cfg) == "viewer"
    assert auth.current_role(db_path, user=co_admin, cfg=cfg) == "admin"
    assert auth.current_role(db_path, user=stranger, cfg=cfg) is None

    assert auth.can_view(db_path, user=viewer, cfg=cfg) is True
    assert auth.can_edit(db_path, user=viewer, cfg=cfg) is False
    assert auth.can_view(db_path, user=co_admin, cfg=cfg) is True
    assert auth.can_edit(db_path, user=co_admin, cfg=cfg) is True

    with collect.connect(db_path) as db:
        auth.remove_user(db, "viewer@example.com", cfg=cfg)
    assert auth.can_view(db_path, user=viewer, cfg=cfg) is False


def test_stats_summary_excludes_user_emails(db_path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "missing.toml"))
    secret_email = "private-driver@example.com"
    with collect.connect(db_path) as db:
        auth.upsert_user(db, secret_email, is_admin=False, cfg={"auth": {"admins": []}})
        summary = stats.summary(db, "2026-W46")
    assert secret_email not in str(summary)


OIDC_ENV = (
    "AUTH_REDIRECT_URI",
    "AUTH_COOKIE_SECRET",
    "AUTH_CLIENT_ID",
    "AUTH_CLIENT_SECRET",
    "AUTH_SERVER_METADATA_URL",
)
FULL_OIDC_TOML = """
[auth]
admins = ["owner@example.com"]
redirect_uri = "https://dash.example/oauth2callback"
cookie_secret = "toml-cookie"
client_id = "toml-client"
client_secret = "toml-secret"
server_metadata_url = "https://idp.example/.well-known/openid-configuration"
"""


@pytest.fixture
def oidc_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point config at a missing file and clear AUTH_* so the real .env / config.toml never leak in."""
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "missing.toml"))
    for var in OIDC_ENV:
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def test_configured_requires_every_oidc_key(monkeypatch: pytest.MonkeyPatch) -> None:
    import streamlit.auth_util as au

    full = dict.fromkeys(auth.OIDC_KEYS, "x")
    for section, expected in (
        ({}, False),
        ({"client_id": "x"}, False),
        ({**full, "client_secret": ""}, False),
        (full, True),
    ):
        monkeypatch.setattr(au, "get_secrets_auth_section", lambda s=section: s)
        assert auth.configured() is expected


def test_unconfigured_or_partial_oidc_writes_an_empty_private_file(
    oidc_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stat

    assert auth.oidc_config() is None and auth.render_streamlit_secrets() == ""
    monkeypatch.setenv("AUTH_CLIENT_ID", "only-this")
    assert auth.oidc_config() is None
    path = auth.write_streamlit_secrets(directory=oidc_env)
    try:
        assert Path(path).read_text() == ""
        assert stat.S_IMODE(Path(path).stat().st_mode) == 0o600
    finally:
        Path(path).unlink()


def test_streamlit_secrets_from_toml_contain_only_the_oidc_table(
    oidc_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stat
    import tomllib

    cfg = oidc_env / "c.toml"
    cfg.write_text(FULL_OIDC_TOML)
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    path = auth.write_streamlit_secrets(directory=oidc_env)
    try:
        assert stat.S_IMODE(Path(path).stat().st_mode) == 0o600
        parsed = tomllib.loads(Path(path).read_text())
    finally:
        Path(path).unlink()
    assert parsed == {
        "auth": {
            "redirect_uri": "https://dash.example/oauth2callback",
            "cookie_secret": "toml-cookie",
            "client_id": "toml-client",
            "client_secret": "toml-secret",
            "server_metadata_url": "https://idp.example/.well-known/openid-configuration",
        }
    }


def test_env_overrides_toml_and_special_characters_survive(oidc_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import tomllib

    cfg = oidc_env / "c.toml"
    cfg.write_text(FULL_OIDC_TOML)
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    tricky = 'a"b\\c\u00e9\U0001f511=#[x]'
    monkeypatch.setenv("AUTH_CLIENT_SECRET", tricky)
    parsed = tomllib.loads(auth.render_streamlit_secrets())
    assert parsed["auth"]["client_secret"] == tricky
    assert parsed["auth"]["client_id"] == "toml-client"


def test_serve_runs_streamlit_with_the_temp_secrets_and_cleans_up(
    oidc_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stat

    from polestar import serve

    cfg = oidc_env / "c.toml"
    cfg.write_text(FULL_OIDC_TOML)
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    monkeypatch.setattr(serve, "load_dotenv", lambda: None)
    seen = {}

    class FakeProc:
        returncode = 0

        def __init__(self, cmd: list[str]) -> None:
            seen["cmd"] = cmd
            path = next(a for a in cmd if a.startswith("--secrets.files=")).split("=", 1)[1]
            seen["path"] = path
            seen["mode"] = stat.S_IMODE(Path(path).stat().st_mode)
            seen["content"] = Path(path).read_text()

        def poll(self) -> int:
            return self.returncode

        def wait(self) -> int:
            return self.returncode

    monkeypatch.setattr(serve.subprocess, "Popen", FakeProc)
    assert serve.run(["--server.port=9999"], app_path="app.py") == 0
    assert seen["cmd"][1:5] == ["-m", "streamlit", "run", "app.py"]
    assert seen["cmd"][-1] == "--server.port=9999"
    assert seen["mode"] == 0o600 and seen["content"] == auth.render_streamlit_secrets()
    assert not Path(seen["path"]).exists()

    def boom(cmd: list[str]) -> Never:
        seen["path"] = cmd[5].split("=", 1)[1]
        raise OSError("cannot start")

    monkeypatch.setattr(serve.subprocess, "Popen", boom)
    with pytest.raises(OSError):
        serve.run()
    assert not Path(seen["path"]).exists()
