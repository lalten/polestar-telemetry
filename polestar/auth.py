"""OIDC authentication, bootstrap admin(s), and SQLite user allowlist.

Streamlit handles OpenID Connect sign-in (`st.login`, `st.logout`, `st.user`).
The OIDC settings come from `AUTH_*` env vars or `[auth]` in config.toml like
every other setting; `polestar.serve` writes them to a temporary 0600 Streamlit
secrets file at startup, so there is no user-managed secrets.toml. Without all
OIDC keys, the dashboard refuses access (fail closed). Only bootstrap admins
(`AUTH_ADMINS` / `[auth] admins`) and emails stored in the `users` table may
view the dashboard; admins may edit costs, place labels, reports, and users."""

import datetime as dt
import json
import os
import tempfile
from contextlib import closing

from . import config
from .collect import connect

MAX_EMAIL = 254
OIDC_KEYS = ("redirect_uri", "cookie_secret", "client_id", "client_secret", "server_metadata_url")


def normalize_email(email):
    return str(email or "").strip().lower()


def validate_email(email):
    norm = normalize_email(email)
    if not norm:
        raise ValueError("Enter an email address.")
    if len(norm) > MAX_EMAIL:
        raise ValueError(f"Email must be at most {MAX_EMAIL} characters.")
    if any(ch.isspace() for ch in norm):
        raise ValueError("Email cannot contain whitespace.")
    local, sep, domain = norm.partition("@")
    if (
        not sep
        or "@" in domain
        or not local
        or not domain
        or "." not in domain
        or domain.startswith(".")
        or domain.endswith(".")
    ):
        raise ValueError("Enter a valid email address.")
    return norm


def configured():
    """True when OIDC `[auth]` is fully configured in Streamlit's runtime secrets."""
    from streamlit.auth_util import get_secrets_auth_section

    sec = get_secrets_auth_section()
    return bool(sec) and all(sec.get(k) for k in OIDC_KEYS)


def oidc_config(cfg=None):
    """The OIDC settings as a dict when all of OIDC_KEYS are set, else None (fail closed)."""
    acfg = (cfg if cfg is not None else config.load())["auth"]
    values = {k: acfg.get(k) for k in OIDC_KEYS}
    return values if all(values.values()) else None


def render_streamlit_secrets(cfg=None):
    """Streamlit secrets TOML with only the `[auth]` OIDC table (empty when not fully configured)."""
    oidc = oidc_config(cfg)
    if oidc is None:
        return ""
    return "[auth]\n" + "".join(f"{k} = {json.dumps(oidc[k], ensure_ascii=False)}\n" for k in OIDC_KEYS)


def write_streamlit_secrets(cfg=None, directory=None):
    """Write the rendered secrets to a private (0600) temp file and return its path."""
    fd, path = tempfile.mkstemp(prefix="polestar-streamlit-secrets-", suffix=".toml", dir=directory)
    try:
        os.chmod(path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(render_streamlit_secrets(cfg))
    except BaseException:
        os.unlink(path)
        raise
    return path


def bootstrap_admins(cfg=None):
    return frozenset((cfg or config.load())["auth"]["admins"])


def _default_user():
    import streamlit as st

    return st.user


def current_user(user=None):
    u = _default_user() if user is None else user
    if not u.get("is_logged_in"):
        return None
    if hasattr(u, "to_dict"):
        return dict(u.to_dict())
    return dict(u)


def user_email(user=None):
    """Normalized email of the signed-in user, or None if logged out, missing, or unverified.

    Rejects an explicit `email_verified=False`, while allowing omitted `email_verified`
    because some self-hosted IdPs (such as Synology SSO Server) do not emit that claim."""
    u = current_user(user)
    if not u:
        return None
    if u.get("email_verified") is False:
        return None
    raw = u.get("email")
    if isinstance(raw, str) and raw.strip():
        return normalize_email(raw)
    return None


def display_name(user=None):
    u = current_user(user)
    if not u:
        return ""
    for claim in ("name", "preferred_username", "username", "email", "sub"):
        val = u.get(claim)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def list_users(db):
    rows = db.execute("SELECT email, is_admin, added_at FROM users ORDER BY is_admin DESC, email ASC").fetchall()
    return [{"email": r[0], "is_admin": bool(r[1]), "added_at": r[2]} for r in rows]


def get_user(db, email):
    norm = normalize_email(email)
    row = db.execute("SELECT email, is_admin, added_at FROM users WHERE email = ?", (norm,)).fetchone()
    if row is None:
        return None
    return {"email": row[0], "is_admin": bool(row[1]), "added_at": row[2]}


def upsert_user(db, email, is_admin=False, actor_email=None, cfg=None):
    norm = validate_email(email)
    if norm in bootstrap_admins(cfg):
        raise ValueError(f"{norm} is already a bootstrap admin in config.")
    if actor_email and normalize_email(actor_email) == norm and not is_admin:
        raise ValueError("You cannot remove your own admin access.")
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    db.execute(
        "INSERT INTO users (email, is_admin, added_at) VALUES (?, ?, ?) "
        "ON CONFLICT(email) DO UPDATE SET is_admin = excluded.is_admin",
        (norm, int(bool(is_admin)), now),
    )
    db.commit()
    return norm


def remove_user(db, email, actor_email=None, cfg=None):
    norm = normalize_email(email)
    if norm in bootstrap_admins(cfg):
        raise ValueError("Bootstrap admins are managed in config and cannot be removed here.")
    if actor_email and normalize_email(actor_email) == norm:
        raise ValueError("You cannot remove your own account.")
    db.execute("DELETE FROM users WHERE email = ?", (norm,))
    db.commit()


def current_role(db_path, user=None, cfg=None):
    if not configured():
        return None
    email = user_email(user)
    if not email:
        return None
    if email in bootstrap_admins(cfg):
        return "admin"
    if not os.path.exists(db_path):
        return None
    with closing(connect(db_path)) as db:
        row = get_user(db, email)
        if row is None:
            return None
        return "admin" if row["is_admin"] else "viewer"


def can_view(db_path, user=None, cfg=None):
    return current_role(db_path, user=user, cfg=cfg) in ("viewer", "admin")


def can_edit(db_path, user=None, cfg=None):
    return current_role(db_path, user=user, cfg=cfg) == "admin"
