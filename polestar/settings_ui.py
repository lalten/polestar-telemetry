"""Admin-only Settings tab for configuring Polestar telemetry from the dashboard."""

from collections.abc import Iterable, Sequence
from contextlib import closing
from typing import Any
from zoneinfo import available_timezones

import streamlit as st

from . import auth, config, report, settings
from .client import DOMAINS
from .collect import connect

REQUESTS_PER_CYCLE = len(DOMAINS)
DAILY_API_LIMIT = 10_000

GENERAL_KEYS = ("timezone", "battery_kwh", "polestar.vin")
POLL_KEYS = ("poll.interval", "poll.interval_active", "alerts.stale_hours", "backup.keep", "backup.interval_hours")
THRESHOLD_KEYS = ("service.warn_days", "service.warn_km", "air.good", "air.moderate", "co2.g_per_kwh")
REPORT_KEYS = ("report.enabled", "report.provider", "report.model", "report.base_url")
POLESTAR_SECRET_FIELDS = (
    ("polestar.app_id", "Client ID (app_id)", "app_id"),
    ("polestar.secret", "Client secret", "secret"),
    ("polestar.account_id", "Account ID (optional)", "account_id"),
)
LLM_SECRET_FIELDS = (
    ("report.anthropic_api_key", "Anthropic API key", "anthropic_api_key"),
    ("report.openai_api_key", "OpenAI API key", "openai_api_key"),
    ("report.gemini_api_key", "Gemini API key", "gemini_api_key"),
    ("report.mistral_api_key", "Mistral API key", "mistral_api_key"),
    ("report.xai_api_key", "xAI API key", "xai_api_key"),
)
ALERT_SECRET_FIELDS = (
    ("alerts.heartbeat_url", "Heartbeat URL (Healthchecks.io)", "heartbeat_url"),
    ("alerts.notify_url", "Notify URL (ntfy-style)", "notify_url"),
)
CARSTATSVIEWER_SECRET_FIELDS = (
    ("carstatsviewer.username", "Username", "username"),
    ("carstatsviewer.password", "Password", "password"),
)


def _notice(key: str = "settings_notice") -> None:
    notice = st.session_state.pop(key, None)
    if not notice:
        return
    level, msg = notice
    if level == "success":
        st.success(msg, icon=":material/check_circle:")
    elif level == "error":
        st.error(msg, icon=":material/error:")
    else:
        st.info(msg, icon=":material/info:")


def _override_label(keys: Sequence[str], overrides: dict[str, Any]) -> str:
    active = [k for k in keys if k in overrides]
    if active:
        return f"UI overrides active ({len(active)}/{len(keys)}): {', '.join(f'`{k}`' for k in active)}"
    return "Using environment / config.toml / built-in defaults."


def _save(
    db_path: str,
    items: dict[str, Any],
    label: str,
    clear_widget_keys: Sequence[str] = (),
    reset_loc_draft: bool = False,
) -> None:
    if not auth.can_edit(db_path):
        st.error("Admin access is required to change settings.", icon=":material/lock:")
        return
    try:
        with closing(connect(db_path)) as db:
            settings.set_many(db, items)
    except ValueError as e:
        st.error(str(e), icon=":material/error:")
        return
    if clear_widget_keys:
        st.session_state["settings_clear_secret_keys"] = list(clear_widget_keys)
    if reset_loc_draft:
        st.session_state["settings_reset_loc_draft"] = True
    st.cache_data.clear()
    st.session_state["settings_notice"] = ("success", f"Saved {label}.")
    st.rerun()


def _reset(db_path: str, keys: Iterable[str], label: str) -> None:
    if not auth.can_edit(db_path):
        st.error("Admin access is required to change settings.", icon=":material/lock:")
        return
    try:
        with closing(connect(db_path)) as db:
            settings.clear_many(db, keys)
    except ValueError as e:
        st.error(str(e), icon=":material/error:")
        return
    st.cache_data.clear()
    st.session_state["settings_notice"] = ("success", f"Reset {label} to env/config defaults.")
    st.rerun()


def _daily_requests_caption(idle_s: float, active_s: float) -> None:
    idle_rate = REQUESTS_PER_CYCLE * (3600 / idle_s)
    active_rate = REQUESTS_PER_CYCLE * (3600 / active_s)
    typical = 4 * active_rate + 20 * idle_rate
    all_day_idle = 24 * idle_rate
    if active_rate <= idle_rate:
        max_active = "24 h" if 24 * active_rate < DAILY_API_LIMIT else "0 h"
    elif all_day_idle >= DAILY_API_LIMIT:
        max_active = "0 h"
    else:
        hrs = (DAILY_API_LIMIT - all_day_idle) / (active_rate - idle_rate)
        max_active = "24 h" if hrs >= 24 else f"~{hrs:.1f} h"
    msg = (
        f"Estimated API usage ({REQUESTS_PER_CYCLE} req/cycle): "
        f"~{typical:,.0f} req/day for 4 h active + 20 h idle · "
        f"max active/day under {DAILY_API_LIMIT:,}: {max_active}."
    )
    if typical > DAILY_API_LIMIT:
        st.warning(msg, icon=":material/warning:")
    else:
        st.caption(msg)


def _render_general(db_path: str, cfg: config.Config, overrides: dict[str, Any], vins: Sequence[str]) -> None:
    st.subheader("General & vehicle")
    tz_options = sorted(available_timezones())
    cur_tz = cfg["timezone"]
    if cur_tz not in tz_options:
        tz_options.insert(0, cur_tz)
    with st.form("settings_general", border=True):
        c1, c2 = st.columns(2)
        tz_in = c1.selectbox(
            "Timezone",
            tz_options,
            index=tz_options.index(cur_tz),
            key="set_timezone",
            help="Used for display times, tariff windows, and period reports.",
        )
        batt_in = c2.number_input(
            "Usable battery (kWh)",
            min_value=40.0,
            max_value=150.0,
            value=float(cfg["battery_kwh"]),
            step=0.5,
            key="set_battery_kwh",
            help="Shared by the dashboard and period reports to turn SoC changes into kWh.",
        )
        vin_in = st.text_input(
            "Vehicle VIN (optional)",
            value=cfg["polestar"]["vin"] or "",
            max_chars=64,
            key="set_vin",
            placeholder="Auto-select from account / database",
            help="Pick one car when your account has more than one; skips /v1/vehicles polling.",
        )
        if vins:
            st.caption(f"VINs seen in database: {', '.join(f'`{v}`' for v in vins)}")
        st.caption(_override_label(GENERAL_KEYS, overrides))
        b1, b2 = st.columns(2)
        if b1.form_submit_button("Save general", width="stretch"):
            _save(
                db_path,
                {"timezone": tz_in, "battery_kwh": float(batt_in), "polestar.vin": vin_in or None},
                "general settings",
            )
        if b2.form_submit_button(
            "Reset general",
            width="stretch",
            disabled=not any(k in overrides for k in GENERAL_KEYS),
        ):
            _reset(db_path, GENERAL_KEYS, "general settings")


def _render_polling(db_path: str, cfg: config.Config, base_cfg: config.Config, overrides: dict[str, Any]) -> None:
    st.subheader("Polling, alerts & backups")
    with st.form("settings_polling", border=True):
        c1, c2 = st.columns(2)
        idle_in = c1.number_input(
            "Idle / AC poll interval (seconds)",
            min_value=10,
            max_value=86400,
            value=int(cfg["interval"]),
            step=30,
            key="set_poll_interval",
        )
        active_in = c2.number_input(
            "Driving / DC poll interval (seconds)",
            min_value=10,
            max_value=86400,
            value=int(cfg["interval_active"]),
            step=10,
            key="set_poll_interval_active",
        )
        _daily_requests_caption(int(idle_in), int(active_in))
        c3, c4, c5 = st.columns(3)
        stale_in = c3.number_input(
            "Stale alert after (hours)",
            min_value=0.5,
            max_value=168.0,
            value=float(cfg["alerts"]["stale_hours"]),
            step=0.5,
            key="set_alerts_stale_hours",
        )
        keep_in = c4.number_input(
            "Backups kept (0 disables)",
            min_value=0,
            max_value=365,
            value=int(cfg["backup"]["keep"]),
            step=1,
            key="set_backup_keep",
        )
        interval_h_in = c5.number_input(
            "Backup interval (hours)",
            min_value=1.0,
            max_value=720.0,
            value=float(cfg["backup"]["interval_hours"]),
            step=1.0,
            key="set_backup_interval_hours",
        )
        bdir = base_cfg["backup"]["dir"]
        st.caption(
            f"Backup directory (env/config only): `{bdir}`"
            if bdir
            else "Backup directory is not set (`BACKUP_DIR` / `[backup] dir`)."
        )
        st.caption(_override_label(POLL_KEYS, overrides))
        b1, b2 = st.columns(2)
        if b1.form_submit_button("Save polling", width="stretch"):
            _save(
                db_path,
                {
                    "poll.interval": int(idle_in),
                    "poll.interval_active": int(active_in),
                    "alerts.stale_hours": float(stale_in),
                    "backup.keep": int(keep_in),
                    "backup.interval_hours": float(interval_h_in),
                },
                "polling, alert & backup settings",
            )
        if b2.form_submit_button(
            "Reset polling",
            width="stretch",
            disabled=not any(k in overrides for k in POLL_KEYS),
        ):
            _reset(db_path, POLL_KEYS, "polling, alert & backup settings")


def _render_thresholds(db_path: str, cfg: config.Config, overrides: dict[str, Any]) -> None:
    st.subheader("Thresholds & CO₂")
    with st.form("settings_thresholds", border=True):
        c1, c2 = st.columns(2)
        warn_days = c1.number_input(
            "Service warn (days)",
            min_value=0,
            max_value=365,
            value=int(cfg["service"]["warn_days"]),
            step=5,
            key="set_service_warn_days",
        )
        warn_km = c2.number_input(
            "Service warn (km)",
            min_value=0,
            max_value=50000,
            value=int(cfg["service"]["warn_km"]),
            step=100,
            key="set_service_warn_km",
        )
        c3, c4, c5 = st.columns(3)
        air_good = c3.number_input(
            "PM2.5 Good limit",
            min_value=0.0,
            max_value=500.0,
            value=float(cfg["air"]["good"]),
            step=1.0,
            key="set_air_good",
        )
        air_mod = c4.number_input(
            "PM2.5 Moderate limit",
            min_value=0.0,
            max_value=500.0,
            value=float(cfg["air"]["moderate"]),
            step=1.0,
            key="set_air_moderate",
        )
        co2_val = cfg["co2_g_per_kwh"]
        co2_in = c5.number_input(
            "Grid CO₂ (g/kWh)",
            min_value=0.0,
            max_value=2000.0,
            value=float(co2_val) if co2_val is not None else None,
            step=5.0,
            key="set_co2_g_per_kwh",
            placeholder="Unset",
            help="Leave blank to hide CO₂ estimates in Insights.",
        )
        st.caption(_override_label(THRESHOLD_KEYS, overrides))
        b1, b2 = st.columns(2)
        if b1.form_submit_button("Save thresholds", width="stretch"):
            if air_good >= air_mod:
                st.error("PM2.5 Good limit must be lower than Moderate limit.", icon=":material/error:")
            else:
                _save(
                    db_path,
                    {
                        "service.warn_days": int(warn_days),
                        "service.warn_km": int(warn_km),
                        "air.good": int(air_good) if float(air_good).is_integer() else float(air_good),
                        "air.moderate": int(air_mod) if float(air_mod).is_integer() else float(air_mod),
                        "co2.g_per_kwh": float(co2_in) if co2_in is not None else None,
                    },
                    "threshold & CO₂ settings",
                )
        if b2.form_submit_button(
            "Reset thresholds",
            width="stretch",
            disabled=not any(k in overrides for k in THRESHOLD_KEYS),
        ):
            _reset(db_path, THRESHOLD_KEYS, "threshold & CO₂ settings")


def _render_reports(db_path: str, cfg: config.Config, overrides: dict[str, Any]) -> None:
    st.subheader("Reports")
    rcfg = cfg["report"]
    provider_options = ["", *report.PROVIDERS.keys()]
    cur_provider = rcfg["provider"] or ""
    if cur_provider not in provider_options:
        cur_provider = ""
    with st.form("settings_reports", border=True):
        enabled_in = st.toggle(
            "Enable period reports",
            value=bool(rcfg["enabled"]),
            key="set_report_enabled",
            help="Turns off the Report tab and skips scheduled reports when disabled.",
        )
        c1, c2 = st.columns(2)
        provider_in = c1.selectbox(
            "LLM provider",
            provider_options,
            index=provider_options.index(cur_provider),
            format_func=lambda p: "Auto (first key set)" if p == "" else p,
            key="set_report_provider",
        )
        model_in = c2.text_input(
            "Model override (optional)",
            value=rcfg["model"] or "",
            max_chars=128,
            key="set_report_model",
            placeholder="Provider default",
        )
        base_url_in = st.text_input(
            "Custom base URL (optional)",
            value=rcfg["base_url"] or "",
            key="set_report_base_url",
            placeholder="e.g. https://proxy.example.com/v1/chat/completions",
        )
        st.caption(_override_label(REPORT_KEYS, overrides))
        b1, b2 = st.columns(2)
        if b1.form_submit_button("Save reports", width="stretch"):
            _save(
                db_path,
                {
                    "report.enabled": bool(enabled_in),
                    "report.provider": provider_in or None,
                    "report.model": model_in or None,
                    "report.base_url": base_url_in or None,
                },
                "report settings",
            )
        if b2.form_submit_button(
            "Reset reports",
            width="stretch",
            disabled=not any(k in overrides for k in REPORT_KEYS),
        ):
            _reset(db_path, REPORT_KEYS, "report settings")


def _secret_status(key: str, overrides: dict[str, Any], base_value: object) -> str:
    if key in overrides:
        return ":material/check_circle: Set in UI"
    if base_value:
        return ":material/settings: Set via env or config"
    return ":material/radio_button_unchecked: Not set"


def _render_secret_clear_buttons(
    db_path: str, fields: Sequence[tuple[str, str, str]], overrides: dict[str, Any]
) -> None:
    present = [(key, label) for key, label, _ in fields if key in overrides]
    if not present:
        return
    cols = st.columns(len(present))
    for col, (key, label) in zip(cols, present, strict=True):
        if col.button(f"Clear {label}", key=f"clear_{key}", width="stretch"):
            _reset(db_path, (key,), label)


def _render_credentials(db_path: str, cfg: config.Config, base_cfg: config.Config, overrides: dict[str, Any]) -> None:
    for widget_key in st.session_state.pop("settings_clear_secret_keys", ()):
        st.session_state[widget_key] = ""
    st.subheader("Credentials & integrations")
    st.caption(
        "Secret inputs are write-only and never echoed back. Leave a field blank to keep its current value. "
        "Secrets saved in the UI are stored in `telemetry.db` and included in automatic SQLite backups."
    )

    with st.form("settings_polestar_creds", border=True, clear_on_submit=True):
        st.markdown("**Polestar Data Portal**")
        updates = {}
        for key, label, field in POLESTAR_SECRET_FIELDS:
            status = _secret_status(key, overrides, base_cfg["polestar"][field])
            val = st.text_input(
                f"{label} — {status}",
                value="",
                type="password",
                key=f"secret_{key}",
                placeholder="Enter new value to update",
            )
            if val.strip():
                updates[key] = val.strip()
        endpoint_in = st.text_input(
            "M2M token endpoint",
            value=cfg["polestar"]["m2m_endpoint"],
            key="set_polestar_m2m_endpoint",
            help="Token URL of the Polestar Data Portal API (may end in /token).",
        )
        b1, b2 = st.columns(2)
        if b1.form_submit_button("Save Polestar credentials", width="stretch"):
            new_endpoint = endpoint_in.strip() or config.DEFAULT_M2M_ENDPOINT
            if new_endpoint != cfg["polestar"]["m2m_endpoint"] or "polestar.m2m_endpoint" in overrides:
                updates["polestar.m2m_endpoint"] = new_endpoint
            if updates:
                _save(
                    db_path,
                    updates,
                    "Polestar credentials",
                    clear_widget_keys=[f"secret_{k}" for k in updates if settings.is_secret(k)],
                )
            else:
                st.info("No changes entered.", icon=":material/info:")
        if b2.form_submit_button(
            "Reset M2M endpoint",
            width="stretch",
            disabled="polestar.m2m_endpoint" not in overrides,
        ):
            _reset(db_path, ("polestar.m2m_endpoint",), "M2M endpoint")
    _render_secret_clear_buttons(db_path, POLESTAR_SECRET_FIELDS, overrides)

    with st.form("settings_llm_keys", border=True, clear_on_submit=True):
        st.markdown("**Report LLM API keys**")
        llm_updates = {}
        for key, label, field in LLM_SECRET_FIELDS:
            status = _secret_status(key, overrides, base_cfg["report"][field])
            val = st.text_input(
                f"{label} — {status}",
                value="",
                type="password",
                key=f"secret_{key}",
                placeholder="Enter new key to update",
            )
            if val.strip():
                llm_updates[key] = val.strip()
        if st.form_submit_button("Save LLM keys", width="stretch"):
            if llm_updates:
                _save(
                    db_path,
                    llm_updates,
                    "LLM API keys",
                    clear_widget_keys=[f"secret_{k}" for k in llm_updates],
                )
            else:
                st.info("No changes entered.", icon=":material/info:")
    _render_secret_clear_buttons(db_path, LLM_SECRET_FIELDS, overrides)

    with st.form("settings_alert_urls", border=True, clear_on_submit=True):
        st.markdown("**Alert URLs**")
        alert_updates = {}
        for key, label, field in ALERT_SECRET_FIELDS:
            status = _secret_status(key, overrides, base_cfg["alerts"][field])
            val = st.text_input(
                f"{label} — {status}",
                value="",
                type="password",
                key=f"secret_{key}",
                placeholder="https://...",
            )
            if val.strip():
                alert_updates[key] = val.strip()
        if st.form_submit_button("Save alert URLs", width="stretch"):
            if alert_updates:
                _save(
                    db_path,
                    alert_updates,
                    "alert URLs",
                    clear_widget_keys=[f"secret_{k}" for k in alert_updates],
                )
            else:
                st.info("No changes entered.", icon=":material/info:")
    _render_secret_clear_buttons(db_path, ALERT_SECRET_FIELDS, overrides)

    with st.form("settings_carstatsviewer", border=True, clear_on_submit=True):
        st.markdown("**Car Stats Viewer webhook**")
        st.caption("Basic Auth for the optional webhook service. It answers 503 until both are set.")
        csv_updates = {}
        for key, label, field in CARSTATSVIEWER_SECRET_FIELDS:
            status = _secret_status(key, overrides, base_cfg["carstatsviewer"][field])
            val = st.text_input(
                f"{label} — {status}",
                value="",
                type="password",
                key=f"secret_{key}",
                placeholder="Enter new value to update",
            )
            if val.strip():
                csv_updates[key] = val.strip()
        if st.form_submit_button("Save webhook credentials", width="stretch"):
            if csv_updates:
                _save(
                    db_path,
                    csv_updates,
                    "webhook credentials",
                    clear_widget_keys=[f"secret_{k}" for k in csv_updates],
                )
            else:
                st.info("No changes entered.", icon=":material/info:")
    _render_secret_clear_buttons(db_path, CARSTATSVIEWER_SECRET_FIELDS, overrides)


def _empty_loc_draft() -> dict[str, Any]:
    return {
        "name": "",
        "lat": 0.0,
        "lon": 0.0,
        "radius_m": settings.DEFAULT_RADIUS_M,
        "price_per_kwh": 0.0,
        "session_fee": None,
        "tariff": [],
    }


def _tariff_summary(loc: dict[str, Any]) -> str:
    tariffs = loc.get("tariff") or []
    if not tariffs:
        return ""
    parts = []
    for t in tariffs:
        days = f" ({', '.join(t['days'])})" if t.get("days") else ""
        parts.append(f"{t['from']}–{t['to']} €{t['price_per_kwh']:.3f}/kWh{days}")
    return " · Tariffs: " + "; ".join(parts)


def _sync_loc_draft(draft: dict[str, Any], nonce: int) -> dict[str, Any]:
    tariffs = []
    for idx, t in enumerate(draft["tariff"]):
        tariffs.append(
            {
                "from": st.session_state.get(f"loc_{nonce}_t_from_{idx}", t["from"]),
                "to": st.session_state.get(f"loc_{nonce}_t_to_{idx}", t["to"]),
                "price_per_kwh": st.session_state.get(f"loc_{nonce}_t_price_{idx}", t["price_per_kwh"]),
                "days": list(st.session_state.get(f"loc_{nonce}_t_days_{idx}", t.get("days", []))),
            }
        )
    return {
        "name": st.session_state.get(f"loc_{nonce}_name", draft["name"]),
        "lat": float(st.session_state.get(f"loc_{nonce}_lat", draft["lat"])),
        "lon": float(st.session_state.get(f"loc_{nonce}_lon", draft["lon"])),
        "radius_m": float(st.session_state.get(f"loc_{nonce}_radius", draft["radius_m"])),
        "price_per_kwh": float(st.session_state.get(f"loc_{nonce}_price", draft["price_per_kwh"])),
        "session_fee": st.session_state.get(f"loc_{nonce}_fee", draft["session_fee"]),
        "tariff": tariffs,
    }


def _draft_to_location(draft: dict[str, Any]) -> dict[str, Any]:
    item = {
        "name": draft["name"],
        "lat": float(draft["lat"]),
        "lon": float(draft["lon"]),
        "radius_m": float(draft["radius_m"]),
        "price_per_kwh": float(draft["price_per_kwh"]),
    }
    if draft["session_fee"] is not None:
        item["session_fee"] = float(draft["session_fee"])
    if draft["tariff"]:
        item["tariff"] = [
            {
                "from": t["from"],
                "to": t["to"],
                "price_per_kwh": float(t["price_per_kwh"]),
                **({"days": t["days"]} if t.get("days") else {}),
            }
            for t in draft["tariff"]
        ]
    return item


def _bump_loc_draft(draft: dict[str, Any], edit_index: int | None = None) -> None:
    st.session_state["loc_draft"] = draft
    st.session_state["loc_edit_index"] = edit_index
    st.session_state["loc_draft_nonce"] = st.session_state.get("loc_draft_nonce", 0) + 1


def _render_locations(
    db_path: str, cfg: config.Config, overrides: dict[str, Any], coord_presets: Sequence[tuple[str, float, float]]
) -> None:
    if st.session_state.pop("settings_reset_loc_draft", False):
        _bump_loc_draft(_empty_loc_draft(), edit_index=None)
    st.subheader("Locations & pricing")

    with st.form("settings_default_price", border=True):
        default_price = cfg["default_price"]
        price_in = st.number_input(
            "Default away price (€/kWh)",
            min_value=0.0,
            max_value=10.0,
            value=max(0.0, float(default_price)) if default_price is not None else None,
            step=0.01,
            format="%.4f",
            key="set_default_price",
            placeholder="Unset",
            help="Used for charge sessions away from any configured location. Leave blank for unknown cost.",
        )
        st.caption(_override_label(("pricing.default_price_per_kwh",), overrides))
        b1, b2 = st.columns(2)
        if b1.form_submit_button("Save default price", width="stretch"):
            _save(
                db_path,
                {"pricing.default_price_per_kwh": float(price_in) if price_in is not None else None},
                "default away price",
            )
        if b2.form_submit_button(
            "Reset default price",
            width="stretch",
            disabled="pricing.default_price_per_kwh" not in overrides,
        ):
            _reset(db_path, ("pricing.default_price_per_kwh",), "default away price")

    locations = list(cfg.get("locations", []))
    st.markdown("**Configured locations**")
    st.caption(_override_label(("locations",), overrides))
    if not locations:
        st.caption("No locations configured yet.")
    for idx, loc in enumerate(locations):
        with st.container(border=True):
            c1, c2, c3 = st.columns([4, 1, 1], vertical_alignment="center")
            fee_txt = f" · €{loc['session_fee']:.2f} fee" if loc.get("session_fee") is not None else ""
            c1.markdown(f"**{loc['name']}** — €{loc['price_per_kwh']:.3f}/kWh{fee_txt}")
            c1.caption(
                f"{loc['lat']:.5f}, {loc['lon']:.5f} · radius {loc.get('radius_m', settings.DEFAULT_RADIUS_M)} m"
                + _tariff_summary(loc)
            )
            if c2.button("Edit", key=f"loc_edit_{idx}", width="stretch"):
                draft = {
                    "name": loc["name"],
                    "lat": float(loc["lat"]),
                    "lon": float(loc["lon"]),
                    "radius_m": float(loc.get("radius_m", settings.DEFAULT_RADIUS_M)),
                    "price_per_kwh": float(loc["price_per_kwh"]),
                    "session_fee": float(loc["session_fee"]) if loc.get("session_fee") is not None else None,
                    "tariff": [
                        {
                            "from": t["from"],
                            "to": t["to"],
                            "price_per_kwh": float(t["price_per_kwh"]),
                            "days": list(t.get("days", [])),
                        }
                        for t in loc.get("tariff", [])
                    ],
                }
                _bump_loc_draft(draft, edit_index=idx)
                st.rerun()
            if c3.button("Delete", key=f"loc_del_{idx}", width="stretch"):
                updated = [item for i, item in enumerate(locations) if i != idx]
                _save(db_path, {"locations": updated}, f"locations (removed {loc['name']})", reset_loc_draft=True)

    if st.button(
        "Reset locations to default",
        width="stretch",
        disabled="locations" not in overrides,
        key="reset_locations_default",
    ):
        _reset(db_path, ("locations",), "locations")

    draft = st.session_state.setdefault("loc_draft", _empty_loc_draft())
    edit_idx = st.session_state.get("loc_edit_index")
    nonce = st.session_state.setdefault("loc_draft_nonce", 0)
    heading = f"Edit location: {draft['name']}" if edit_idx is not None else "Add location"
    with st.container(border=True):
        st.markdown(f"**{heading}**")
        if coord_presets:
            p1, p2 = st.columns([3, 1], vertical_alignment="bottom")
            preset_idx = p1.selectbox(
                "Prefill coordinates from known place",
                range(len(coord_presets)),
                format_func=lambda i: f"{coord_presets[i][0]} ({coord_presets[i][1]:.4f}, {coord_presets[i][2]:.4f})",
                key="loc_preset_select",
            )
            if p2.button("Fill coordinates", width="stretch", key="loc_fill_coords"):
                synced = _sync_loc_draft(draft, nonce)
                p_label, p_lat, p_lon = coord_presets[preset_idx]
                synced["lat"] = float(p_lat)
                synced["lon"] = float(p_lon)
                if not synced["name"].strip() and p_label != "Car's last position":
                    synced["name"] = p_label[: settings.MAX_LOCATION_NAME]
                _bump_loc_draft(synced, edit_index=edit_idx)
                st.rerun()

        r1c1, r1c2, r1c3 = st.columns([2, 1, 1])
        r1c1.text_input(
            "Name",
            value=draft["name"],
            max_chars=settings.MAX_LOCATION_NAME,
            key=f"loc_{nonce}_name",
            placeholder="e.g. Home",
        )
        r1c2.number_input(
            "Latitude",
            min_value=-90.0,
            max_value=90.0,
            value=float(draft["lat"]),
            format="%.6f",
            key=f"loc_{nonce}_lat",
        )
        r1c3.number_input(
            "Longitude",
            min_value=-180.0,
            max_value=180.0,
            value=float(draft["lon"]),
            format="%.6f",
            key=f"loc_{nonce}_lon",
        )

        r2c1, r2c2, r2c3 = st.columns(3)
        r2c1.number_input(
            "Radius (m)",
            min_value=1.0,
            max_value=10000.0,
            value=float(draft["radius_m"]),
            step=10.0,
            key=f"loc_{nonce}_radius",
        )
        r2c2.number_input(
            "Base price (€/kWh)",
            min_value=0.0,
            max_value=10.0,
            value=float(draft["price_per_kwh"]),
            step=0.01,
            format="%.4f",
            key=f"loc_{nonce}_price",
        )
        r2c3.number_input(
            "Session fee (€, optional)",
            min_value=0.0,
            max_value=100.0,
            value=float(draft["session_fee"]) if draft["session_fee"] is not None else None,
            step=0.1,
            format="%.2f",
            placeholder="None",
            key=f"loc_{nonce}_fee",
        )

        st.caption("Time-of-use tariffs (optional). Windows may cross midnight; `from = to` means the whole day.")
        for t_idx, t in enumerate(draft["tariff"]):
            tc1, tc2, tc3, tc4, tc5 = st.columns([1, 1, 1, 2, 1], vertical_alignment="bottom")
            tc1.text_input("From (HH:MM)", value=t["from"], key=f"loc_{nonce}_t_from_{t_idx}", max_chars=5)
            tc2.text_input("To (HH:MM)", value=t["to"], key=f"loc_{nonce}_t_to_{t_idx}", max_chars=5)
            tc3.number_input(
                "Price (€/kWh)",
                min_value=0.0,
                max_value=10.0,
                value=float(t["price_per_kwh"]),
                step=0.01,
                format="%.4f",
                key=f"loc_{nonce}_t_price_{t_idx}",
            )
            tc4.multiselect(
                "Days (blank = all)",
                list(settings.VALID_DAYS),
                default=list(t.get("days", [])),
                key=f"loc_{nonce}_t_days_{t_idx}",
            )
            if tc5.button("Remove", key=f"loc_rm_tariff_{t_idx}", width="stretch"):
                synced = _sync_loc_draft(draft, nonce)
                synced["tariff"].pop(t_idx)
                _bump_loc_draft(synced, edit_index=edit_idx)
                st.rerun()

        if st.button("Add tariff window", key="loc_add_tariff"):
            synced = _sync_loc_draft(draft, nonce)
            synced["tariff"].append({"from": "23:00", "to": "07:00", "price_per_kwh": 0.0, "days": []})
            _bump_loc_draft(synced, edit_index=edit_idx)
            st.rerun()

        a1, a2 = st.columns(2)
        if a1.button("Save location", width="stretch", key="loc_save_btn"):
            synced = _sync_loc_draft(draft, nonce)
            cand = _draft_to_location(synced)
            updated = list(locations)
            if edit_idx is not None and 0 <= edit_idx < len(updated):
                updated[edit_idx] = cand
            else:
                updated.append(cand)
            _save(db_path, {"locations": updated}, f"location {cand['name']}", reset_loc_draft=True)
        if edit_idx is not None and a2.button("Cancel edit", width="stretch", key="loc_cancel_btn"):
            _bump_loc_draft(_empty_loc_draft(), edit_index=None)
            st.rerun()


def render(
    db_path: str,
    cfg: config.Config,
    base_cfg: config.Config,
    overrides: dict[str, Any],
    vins: Sequence[str] = (),
    coord_presets: Sequence[tuple[str, float, float]] = (),
) -> None:
    """Render the admin-only Settings tab."""
    _notice()
    st.caption(
        "Changes saved here are stored in SQLite and override `config.toml` and environment variables immediately. "
        "Bootstrap settings (`DB_PATH`, `CONFIG_PATH`, `AUTH_*`, `BACKUP_DIR`) remain env/config only."
    )
    _render_general(db_path, cfg, overrides, vins)
    _render_locations(db_path, cfg, overrides, coord_presets)
    _render_polling(db_path, cfg, base_cfg, overrides)
    _render_thresholds(db_path, cfg, overrides)
    _render_reports(db_path, cfg, overrides)
    _render_credentials(db_path, cfg, base_cfg, overrides)
