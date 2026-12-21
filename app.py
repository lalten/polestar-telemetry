"""Streamlit dashboard over data/telemetry.db. Run: mise run app"""

import json
import math
import os
import sqlite3
from contextlib import closing
from typing import Any, Never
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

from polestar import (
    auth,
    charging,
    collect,
    config,
    costs,
    derive,
    insights,
    path,
    report,
    settings,
    settings_ui,
    stats,
    theme,
    views,
)
from polestar.client import DOMAINS
from polestar.collect import connect
from polestar.derive import CHARGING_STATES
from polestar.views import (
    activity_grid_chart,
    bar_chart,
    charging_notes,
    chips,
    empty,
    fmt_daily,
    line_chart,
    location_map,
    rgba,
    soc_gauge,
)

DB_PATH = collect.db_path()

st.set_page_config(
    page_title="Polestar telemetry",
    page_icon=":material/electric_car:",
    layout="wide",
    initial_sidebar_state="collapsed",
)
st.markdown(theme.CSS, unsafe_allow_html=True)


def _auth_gate(error: str | None = None, caption: str | None = None, action: str | None = None) -> Never:
    _, mid, _ = st.columns([1, 2, 1])
    with mid, st.container(border=True):
        st.subheader("Polestar telemetry")
        if error:
            st.error(error, icon=":material/lock:")
        if caption:
            st.caption(caption)
        if action == "login" and st.button("Sign in", width="stretch"):
            st.login()
        elif action == "logout" and st.button("Sign out", width="stretch"):
            st.logout()
    st.stop()


# OIDC login gate: nothing below runs, so no data is read, until an allowed user is signed in.
if not auth.configured():
    _auth_gate(
        "Authentication is not configured. Set the `AUTH_*` environment variables (or `[auth]` in "
        "config.toml) and start the dashboard with `python -m polestar.serve`."
    )
if auth.current_user() is None:
    _auth_gate(action="login")
if not (email := auth.user_email()):
    _auth_gate("Your identity provider did not return a verified email address.", action="logout")
if not auth.can_view(DB_PATH):
    _auth_gate("You are not authorized to view this dashboard.", caption=f"Signed in as {email}", action="logout")

CFG = config.load()
LOCAL_TZ = ZoneInfo(CFG["timezone"])  # not the machine's: the server container runs in UTC


def manual_costs() -> dict[int, float]:
    with closing(connect(DB_PATH)) as db:
        return costs.load(db)


def manual_locations() -> dict[int, str]:
    with closing(connect(DB_PATH)) as db:
        return costs.load_locations(db)


def battery_kwh() -> float:
    return float(CFG["battery_kwh"])


@st.cache_data(ttl=60)
def load_all(
    path: str, tz: str, vin: str | None = None
) -> tuple[dict[str, pd.DataFrame], dict[str, tuple[int, float]]]:
    with closing(connect(path)) as db:
        v = config.resolve_vin(db, vin)
        data = {d: derive.load(db, d, vin=v) for d in DOMAINS}
        counts = (
            {
                d: (n, last)
                for d, n, last in db.execute(
                    "SELECT domain, COUNT(*), MAX(ts) FROM snapshots WHERE vin = ? GROUP BY 1", (v,)
                )
            }
            if v
            else {}
        )
    for df in data.values():
        if not df.empty:
            df["time"] = df["time"].dt.tz_convert(tz)
    return data, counts


@st.fragment(run_every=60)
def now_tab() -> None:
    if not auth.can_view(DB_PATH):
        st.rerun(scope="app")
    cfg = config.load()
    data, _ = load_all(DB_PATH, tz=cfg["timezone"], vin=cfg["vin"])
    battery, location = data["battery"], data["location"]
    if battery.empty:
        empty("No battery data yet.")
        return
    b = battery.iloc[-1]
    charging = b.get("chargingStatusV2") in CHARGING_STATES
    now = pd.Timestamp.now(tz=cfg["timezone"])
    avail = data["availability"]
    driving = (not avail.empty) and avail.iloc[-1].get("usageMode") in insights.DRIVING_MODES

    with st.container(border=True, key="hero"):
        status = str(b.get("chargingStatusV2", "")).removeprefix("CHARGING_STATUS_V2_").replace("_", " ").capitalize()
        if driving:  # what the car is doing beats its (idle) charge state
            st.markdown(theme.chip("Driving", True, "gold"), unsafe_allow_html=True)
        else:
            st.markdown(theme.chip("Parked" if status in ("Idle", "") else status, charging), unsafe_allow_html=True)
        left, right = st.columns([1, 2], vertical_alignment="center")
        soc = b.get("batteryChargeLevelPercentage")
        if pd.notna(soc):
            left.plotly_chart(soc_gauge(soc), width="stretch", key="soc_gauge", config={"displayModeBar": False})
        with right:
            rng = b.get("estimatedDistanceToEmptyKm")
            if pd.notna(rng):
                st.markdown(
                    f'<div class="pt-sub">Estimated range</div><div class="pt-big" style="margin-bottom:.6rem">{rng:.0f} km</div>',
                    unsafe_allow_html=True,
                )
            if charging:
                sessions = derive.price_sessions(
                    derive.charge_sessions(battery, battery_kwh()),
                    location,
                    cfg,
                    battery,
                    manual=manual_costs(),
                    locations=manual_locations(),
                )
                cur = sessions.iloc[-1] if not sessions.empty else None
                c = st.columns(3)
                c[0].metric(
                    "Power",
                    f"{(b.get('chargingPowerWatts') or 0) / 1000:.1f} kW",
                    str(b.get("chargingType", "")).removeprefix("CHARGING_TYPE_") or None,
                    delta_color="off",
                    delta_arrow="off",
                )
                part = cur is not None and bool(cur["partial"])  # began before tracking: lower bound
                note = (
                    (
                        "Energy since the first reading we stored. Charging began before tracking started, "
                        "so the real total is higher."
                    )
                    if part
                    else None
                )
                c[1].metric(
                    "Added",
                    f"{cur['kwh_from_power']:.1f} kWh" if cur is not None else "—",
                    "since tracking began" if part else None,
                    delta_color="off",
                    delta_arrow="off",
                    help=note,
                )
                cost = f"€{cur['cost']:.2f}" if cur is not None and pd.notna(cur["cost"]) else "—"
                place = cur["location"] if cur is not None and isinstance(cur["location"], str) else None
                c[2].metric("Cost", cost, place, delta_color="off", delta_arrow="off", help=note)
            if charging or b.get("chargerConnectionStatus") == "CHARGER_CONNECTION_STATUS_CONNECTED":
                with closing(connect(DB_PATH)) as ndb:  # this fragment reruns every minute: do not leak connections
                    notes = charging_notes(ndb, b, charging, now, cfg, location)
                for line_note in notes:
                    st.markdown(line_note)
        age = int((now - b["time"]).total_seconds() // 60)
        st.caption(
            f"Last battery event {b['time']:%d %b %H:%M} ({age} min ago)"
            + (f" · driving since {avail.iloc[-1]['time']:%H:%M}" if driving else "")
        )

    line_md, warn = chips(data["exterior"], data["health"], data["preCleaning"], cfg, driving)
    if line_md:
        st.markdown(line_md)
    if warn:
        st.warning(warn, icon=":material/build:")

    if not location.empty and "coordinate.latitude" in location:
        with st.container(border=True):
            st.plotly_chart(location_map(location.iloc[-1], cfg), width="stretch", key="car_map")
            seen = location["time"].iloc[-1]
            mins = int((now - seen).total_seconds() // 60)
            ago = f"{mins // 60} h {mins % 60:02d} min ago" if mins >= 60 else f"{mins} min ago"
            st.caption(f"Last position {seen:%d %b %H:%M} ({ago})")
            if driving and seen < avail.iloc[-1]["time"]:
                st.caption(
                    ":material/info: No position reported since the drive began; the pin is where the car was last seen."
                )


# ---- sidebar -------------------------------------------------------------
with st.sidebar:
    st.header("Account")
    if st.button("Reload data"):
        st.cache_data.clear()
    role_label = "Admin" if auth.can_edit(DB_PATH) else "Viewer"
    name = auth.display_name()
    signed_email = auth.user_email()
    who = f"{name} ({signed_email})" if name and name.lower() != signed_email else (signed_email or name)
    st.caption(f"Signed in as {who} · {role_label}")
    if st.button("Sign out"):
        st.logout()

st.title("Polestar 2")
# on the page, not in the collapsed sidebar: it filters six tabs, so the chosen period stays in view
period_days = st.segmented_control(
    "Period",
    [1, 7, 30, 90, 365, 0],
    default=30,
    required=True,
    key="period",
    format_func=lambda d: "All" if d == 0 else "1 year" if d == 365 else "1 day" if d == 1 else f"{d} days",
    label_visibility="collapsed",
    help="Filters Trips, Charging, Battery, Insights, Path and Air.",
)

if not os.path.exists(DB_PATH):
    st.error(f"No database at {DB_PATH}. Run `uv run python -m polestar.collect --once` first.")
    st.stop()

data, counts = load_all(DB_PATH, tz=LOCAL_TZ.key, vin=config.load()["vin"])
battery, odometer, location = data["battery"], data["odometer"], data["location"]

now_local = pd.Timestamp.now(tz=LOCAL_TZ)
xrange = None  # x-axis span of time charts: the chosen period, so the axis changes even when data is sparse
if period_days:
    cutoff = now_local - pd.Timedelta(days=period_days)
    xrange = [cutoff, now_local]
    battery_v = battery[battery["time"] >= cutoff] if not battery.empty else battery
else:
    battery_v = battery

all_trips = derive.trips(odometer, battery, availability=data["availability"], battery_kwh=battery_kwh())
all_sessions = derive.charge_sessions(battery, battery_kwh())
trip_table = all_trips[all_trips["start"] >= cutoff] if period_days and not all_trips.empty else all_trips
sessions = all_sessions[all_sessions["start"] >= cutoff] if period_days and not all_sessions.empty else all_sessions
sessions = derive.price_sessions(
    sessions, location, config.load(), battery, manual=manual_costs(), locations=manual_locations()
)

IS_ADMIN = auth.can_edit(DB_PATH)
REPORT_ON = CFG["report"]["enabled"]  # [report] enabled = false hides the Report tab
names = ["Now", "Report", "Trips", "Charging", "Battery", "Insights", "Path", "Air", "Data"]
if not REPORT_ON:
    names.remove("Report")
if IS_ADMIN:
    names.extend(["Users", "Settings"])
tabs = dict(zip(names, st.tabs(names), strict=True))
tab_now, tab_trips, tab_charge, tab_batt, tab_ins, tab_path, tab_air, tab_data = (
    tabs[n] for n in ("Now", "Trips", "Charging", "Battery", "Insights", "Path", "Air", "Data")
)

# ---- now -----------------------------------------------------------------
with tab_now:
    now_tab()

# ---- period reports ------------------------------------------------------
REPORT_KIND = {7: "week", 30: "month", 90: "quarter", 365: "year"}  # the Period control picks the kind of report
ADJ = {"week": "weekly", "month": "monthly", "quarter": "quarterly", "year": "yearly"}


def show_report(rdb: sqlite3.Connection, pid: str, heading: str | None = None) -> None:
    r = report.get(rdb, pid)
    assert r is not None  # pid comes from report.list_reports
    with st.container(border=True):
        if heading:  # the All view has no selector naming the period
            st.caption(heading)
        st.markdown(r["markdown"])
    st.caption(
        f"Report ({r['model']}) written on {r['created_at'][:10]} from estimated figures; "
        "only aggregates were sent, no VIN or coordinates."
    )
    with st.expander("Numbers behind it"):
        st.json(json.loads(r["stats"]), expanded=1)


def _due_notice(out: dict[str, Any]) -> tuple[str, str]:
    gen = [r for r in out["results"] if r["status"] == "generated"]
    failed = [r for r in out["results"] if r["status"] == "failed"]
    parts = []
    if gen:
        parts.append("Generated " + ", ".join(stats.label(r["period"]) for r in gen))
    if failed:
        parts.append("Failed " + ", ".join(f"{stats.label(r['period'])} ({r['error']})" for r in failed))
    msg = ". ".join(parts) + "." if parts else "Nothing was due."
    if failed and not gen:
        return "error", msg
    if failed:
        return "warning", msg
    return "success", msg


def report_admin_panel(
    rdb: sqlite3.Connection,
    kind: str | None,
    reports: list[dict[str, Any]],
    failure: dict[str, Any] | None,
    all_trips: pd.DataFrame,
    all_sessions: pd.DataFrame,
    now_local: pd.Timestamp,
    expanded: bool | None = None,
) -> None:
    if expanded is None:
        expanded = not reports and auth.can_edit(DB_PATH)
    with st.expander("Generate report", expanded=expanded):
        if not views.admin_gate(DB_PATH):
            return
        cfg = config.load()
        model_label, provider_err = report.provider_status(cfg)
        if provider_err:
            st.caption(
                f":material/key_off: {provider_err}. In Docker Compose, pass the API key to the `app` service and restart."
            )
        elif kind is None:
            due_ids = report.due(rdb, now_local)
            c1, c2 = st.columns([2, 1], vertical_alignment="bottom")
            if due_ids:
                c1.caption("Due: " + ", ".join(stats.label(p) for p in due_ids))
            else:
                c1.caption("All ended periods with data already have reports.")
            if c2.button(
                "Run due reports", key="report_gen_all", width="stretch", disabled=not due_ids
            ) and auth.can_edit(DB_PATH):
                if not report.RUN_LOCK.acquire(blocking=False):
                    st.info(
                        "A report is already being generated. Wait a moment and reload.",
                        icon=":material/hourglass_top:",
                    )
                else:
                    try:
                        with st.spinner("Generating due reports…"):
                            out = report.run_due(rdb, now=now_local)
                    except RuntimeError as e:
                        st.error(str(e), icon=":material/error:")
                    else:
                        st.session_state["report_notice"] = _due_notice(out)
                        st.rerun()
                    finally:
                        report.RUN_LOCK.release()
            st.caption(
                f"Uses `{model_label}`. Pick 7 days, 30 days, 90 days or 1 year above to generate or regenerate a specific period."
            )
        else:
            avail_periods = stats.periods_with_data(all_trips, all_sessions, kind, LOCAL_TZ)
            if not avail_periods:
                st.caption(f"No trips or charge sessions yet to write a {ADJ[kind]} report from.")
            else:
                existing = {r["week"] for r in reports}
                today = now_local.date()
                in_progress = {p for p in avail_periods if stats.bounds(p)[2] > today}
                if failure and failure["week"] in avail_periods:
                    default_idx = avail_periods.index(failure["week"])
                else:
                    ended_missing = [p for p in avail_periods if p not in in_progress and p not in existing]
                    ended = [p for p in avail_periods if p not in in_progress]
                    pick_default = ended_missing[0] if ended_missing else (ended[0] if ended else avail_periods[0])
                    default_idx = avail_periods.index(pick_default)

                def fmt_period(p: str) -> str:
                    tags = []
                    if p in in_progress:
                        tags.append("in progress")
                    if p in existing:
                        tags.append("exists")
                    return f"{stats.label(p)} ({', '.join(tags)})" if tags else stats.label(p)

                c1, c2 = st.columns([2, 1], vertical_alignment="bottom")
                target = c1.selectbox(
                    "Period", avail_periods, index=default_idx, format_func=fmt_period, key=f"report_gen_pick_{kind}"
                )
                is_regen = target in existing
                btn_label = "Regenerate report" if is_regen else "Generate report"
                if c2.button(btn_label, key=f"report_gen_{kind}", width="stretch") and auth.can_edit(DB_PATH):
                    if not report.RUN_LOCK.acquire(blocking=False):
                        st.info(
                            "A report is already being generated. Wait a moment and reload.",
                            icon=":material/hourglass_top:",
                        )
                    else:
                        try:
                            with st.spinner(f"Generating {ADJ[kind]} report for {stats.label(target)}…"):
                                res = report.run_period(rdb, target, force=is_regen)
                        finally:
                            report.RUN_LOCK.release()
                        if res["status"] == "generated":
                            st.session_state[f"report_pick_{kind}"] = target
                            st.session_state["report_notice"] = (
                                "success",
                                f"Generated {ADJ[kind]} report for {stats.label(target)}.",
                            )
                            st.rerun()
                        elif res["status"] == "failed":
                            if res["preserved"]:
                                st.session_state["report_notice"] = (
                                    "error",
                                    f"Could not regenerate {stats.label(target)}: {res['error']}. The existing report was kept.",
                                )
                            st.rerun()
                        elif res["status"] == "no_data":
                            st.info(res["error"], icon=":material/info:")
                note = f"Uses `{model_label}` (aggregates only, no VIN or coordinates)."
                if target in in_progress:
                    note += " This period has not ended yet; the report will cover data so far."
                st.caption(note)
        with st.container(border=True):
            sched = report.effective_schedule(rdb)
            if "report_sched_enabled" not in st.session_state:
                st.session_state["report_sched_enabled"] = sched["enabled"]
            if st.session_state.get("report_sched_cadence") not in report.SCHEDULE_CADENCES:
                st.session_state["report_sched_cadence"] = sched["cadence"]
            auto_on = st.toggle(
                "Run due reports automatically",
                key="report_sched_enabled",
                help="The collector checks at 00:00 at the start of each interval and writes any newly ended period that has data.",
            )
            s1, s2 = st.columns([2, 1], vertical_alignment="bottom")
            cadence = (
                s1.segmented_control(
                    f"Schedule ({cfg['report']['timezone']})",
                    list(report.SCHEDULE_CADENCES),
                    format_func=str.capitalize,
                    required=True,
                    key="report_sched_cadence",
                    disabled=not auto_on,
                )
                or report.DEFAULT_SCHEDULE_CADENCE
            )  # never empty: required=True
            if s2.button("Save schedule", key="report_sched_save", width="stretch") and auth.can_edit(DB_PATH):
                report.set_schedule(rdb, auto_on, cadence)
                msg = (
                    f"Automatic reports set to {report.SCHEDULE_DESC[cadence]} ({cfg['report']['timezone']})."
                    if auto_on
                    else "Automatic reports turned off."
                )
                st.session_state["report_notice"] = ("success", msg)
                st.rerun()
            checked = f" · last checked {sched['last_run_date']}" if sched["last_run_date"] else ""
            if sched["enabled"]:
                st.caption(
                    f"{report.SCHEDULE_DESC[sched['cadence']]} {cfg['report']['timezone']}{checked}. Applies on the next collector poll."
                )
            else:
                st.caption(f"Automatic reports are off{checked}. Applies on the next collector poll.")


if REPORT_ON:
    with tabs["Report"], closing(connect(DB_PATH)) as rdb:
        kind = REPORT_KIND.get(period_days)
        if period_days == 1:
            st.caption(":material/info: Reports start at 7 days: pick 7 days, 30 days, 90 days or 1 year.")
        else:
            notice = st.session_state.pop("report_notice", None)
            if notice:
                level, msg = notice
                if level == "success":
                    st.success(msg, icon=":material/check_circle:")
                elif level == "warning":
                    st.warning(msg, icon=":material/warning:")
                else:
                    st.error(msg, icon=":material/error:")
            if kind is None:  # All: the latest report of each kind
                shown = 0
                for k in stats.KINDS:
                    reports = report.list_reports(rdb, k)
                    if reports:
                        st.subheader(ADJ[k].capitalize())
                        show_report(rdb, reports[0]["week"], f"Latest {k} · {stats.label(reports[0]['week'])}")
                        shown += 1
                if not shown:
                    cfg_r = config.load()
                    sched = report.effective_schedule(rdb)
                    base = (
                        f"No report yet. The collector checks {report.SCHEDULE_WHEN[sched['cadence']]} ({cfg_r['report']['timezone']}) "
                        "and writes each weekly, monthly, quarterly and yearly report once it ends"
                        if sched["enabled"]
                        else "No report yet. Automatic report scheduling is off"
                    )
                    hint = "; generate one below." if IS_ADMIN else "."
                    empty(base + hint, ":material/auto_awesome:")
                report_admin_panel(
                    rdb, None, [], None, all_trips, all_sessions, now_local, expanded=(shown == 0) and IS_ADMIN
                )
            else:
                reports = report.list_reports(rdb, kind)
                failure = report.latest_failure(rdb, kind)
                if failure:
                    st.warning(
                        f"The {ADJ[kind]} report for {stats.label(failure['week'])} could not be written: {failure['error']} "
                        f"({failure['failed_at'][:16].replace('T', ' ')} UTC)."
                        + (" The report below is the previous one." if reports else ""),
                        icon=":material/error:",
                    )
                if not reports:
                    cfg_r = config.load()
                    sched = report.effective_schedule(rdb)
                    ends = stats.bounds(stats.period_id(kind, now_local.date()))[2]
                    when = report.next_schedule_on_or_after(sched["cadence"], ends)
                    base = (
                        f"No {ADJ[kind]} report yet. The first is written on {when:%-d %b %Y}, once the current {kind} ends"
                        if sched["enabled"]
                        else f"No {ADJ[kind]} report yet. Automatic report scheduling is off"
                    )
                    hint = "; generate one below." if IS_ADMIN else "."
                    empty(base + hint, ":material/auto_awesome:")
                else:
                    ids = [r["week"] for r in reports]
                    pick_key = f"report_pick_{kind}"
                    if st.session_state.get(pick_key) not in ids:
                        st.session_state.pop(pick_key, None)
                    pid = st.selectbox(
                        ADJ[kind].capitalize() + " report",
                        ids,
                        format_func=stats.label,
                        key=pick_key,
                        label_visibility="collapsed",
                    )
                    show_report(rdb, pid)
                    st.caption(f"Reports cover calendar {kind}s, not the rolling {period_days} days of the other tabs.")
                report_admin_panel(rdb, kind, reports, failure, all_trips, all_sessions, now_local)

# ---- trips ---------------------------------------------------------------
with tab_trips:
    if trip_table.empty:
        empty(
            "No trips yet. A trip appears once the car reports a drive; keep the collector running while you drive.",
            ":material/route:",
        )
    else:
        c = st.columns(3)
        c[0].metric("Trips", len(trip_table), border=True)
        c[1].metric("Distance", f"{trip_table['km'].sum():.0f} km", border=True)
        kwh100 = derive.avg_consumption(trip_table)
        c[2].metric(
            "Avg consumption (est.)",
            f"{kwh100:.1f} kWh/100 km" if pd.notna(kwh100) else "—",
            border=True,
            help="From the SoC drop over trips with separate battery readings at both ends, excluding short trips, multi-hour gaps and trips with charging in between.",
        )
        with closing(connect(DB_PATH)) as ldb:  # place names for the tooltip, as on the Path tab
            positions, _, _ = path.label_positions(location, config.load(), path.load_labels(ldb))
        legs = trip_table.sort_values("start").reset_index(drop=True)
        legs = legs.assign(**path.stops(legs, positions)[["frm", "to"]])
        st.plotly_chart(views.distance_chart(legs, xrange), width="stretch")
        eff = trip_table.dropna(subset=["kwh_per_100km"])
        if len(eff):
            fig = line_chart(
                eff, "start", "kwh_per_100km", "Consumption per trip (estimated from SoC)", "kWh/100 km", mode="markers"
            )  # independent trips: dots, not a line
            top = eff["kwh_per_100km"].quantile(0.98) * 1.15  # one odd short trip must not flatten the rest
            if top > 0 and eff["kwh_per_100km"].max() > top:
                low = min(0.0, float(eff["kwh_per_100km"].min()) * 1.15)
                fig.update_yaxes(range=[low, top])
            st.plotly_chart(
                fig.update_xaxes(range=xrange) if xrange else fig, width="stretch"
            )  # lines up with the bars
            if top > 0 and eff["kwh_per_100km"].max() > top:
                st.caption(
                    f"{int((eff['kwh_per_100km'] > top).sum())} trip(s) above {top:.0f} kWh/100 km are off the "
                    "chart (short trips where a 1 % SoC step is a large share); they are in the table."
                )
        with st.expander("Table"):
            views.table(trip_table)

# ---- charging ------------------------------------------------------------
with tab_charge:
    has_saving_tip = (not sessions.empty) and float(sessions["saving"].sum()) > 0.005
    if sessions.empty:
        empty("No charging sessions yet.", ":material/ev_station:")
    else:
        cdb = connect(DB_PATH)
        amp = charging.amp_limit(charging.latest_payload(cdb, "ampLimit"))
        cdb.close()
        c = st.columns(4)
        c[0].metric(
            "Energy",
            f"{sessions['kwh_from_power'].sum():.0f} kWh",
            border=True,
            help=f"{len(sessions)} session(s) in this period. Integrated from charging power (measured at the charger, includes losses).",
        )
        c[1].metric("Peak power", f"{sessions['peak_kw'].max():.1f} kW", border=True)
        priced = sessions["cost"].notna()
        c[2].metric(
            "Cost",
            f"€{sessions['cost'].sum():.2f}",
            border=True,
            help=f"{int(priced.sum())} of {len(sessions)} sessions at a priced location (config.toml)",
        )
        has_tariff = any(l.get("tariff") for l in config.load()["locations"])
        c[3].metric(
            "Missed saving",
            f"€{sessions['saving'].sum():.2f}" if has_tariff else "—",
            border=True,
            help="Energy charged at peak rates, priced at the cheapest rate instead. Needs time-of-use "
            "tariffs in config.toml; it assumes the charging could all move to the cheap window.",
        )
        capped = sum(charging.amp_check(amp, m) is not None for m in sessions["median_amps"].dropna())
        if capped:
            st.warning(
                f"{capped} of {len(sessions)} sessions ran below the {amp:.0f} A limit set in the car; "
                "the wall box, cable or grid may be capping the current.",
                icon=":material/speed:",
            )
        pick = st.selectbox(
            "Session",
            sessions.index[::-1],
            format_func=lambda i: f"{sessions.loc[i, 'start']:%d %b %H:%M} · {sessions.loc[i, 'type'] or '?'}",
        )
        s = sessions.loc[pick]
        cw = battery[(battery["time"] >= s["start"]) & (battery["time"] <= s["end"])].copy()
        cw["kw"] = pd.to_numeric(cw.get("chargingPowerWatts"), errors="coerce") / 1000
        st.plotly_chart(
            line_chart(cw, "time", "kw", "Charging power", "kW", mode="lines+markers", step=True), width="stretch"
        )
        place = (s["location"] if isinstance(s["location"], str) else "unpriced location") + (
            " (set manually)" if s["location_manual"] else ""
        )
        cost = (
            "cost unknown"
            if pd.isna(s["cost"])
            else f"€{s['cost']:.2f} (entered manually)"
            if s["manual"]
            else f"€{s['cost']:.2f} at €{s['price_per_kwh']:.2f}/kWh"
            + (f" + €{s['fee']:.2f} session fee" if s["fee"] else "")
        )
        if s["partial"]:
            st.caption(
                ":material/info: This session began before tracking started, so energy and SoC change are lower bounds."
            )
        if pd.notna(s["saving"]) and s["saving"] > 0.005:
            st.info(
                f"Part of this session was at peak rates: the same energy at the cheapest rate would have cost "
                f"€{s['saving']:.2f} less (€{s['cost']:.2f} instead of €{s['cost_cheapest']:.2f}).",
                icon=":material/savings:",
            )
        st.caption(
            f"SoC {s['soc_start']:.0f} → {s['soc_end']:.0f} %, "
            f"{s['kwh_from_power']:.1f} kWh from power / {s['kwh_from_soc']:.1f} kWh from SoC. "
            f"{place}: {cost}."
        )
        with st.expander("Correct the location or cost", expanded=bool(s["manual"] or s["location_manual"])):
            if views.admin_gate(DB_PATH):
                sk = costs.key(s["start"])
                names = [x["name"] for x in config.load()["locations"]]
                other = "Other place…"
                cur = s["location"] if isinstance(s["location"], str) else None
                opts = names + [other]
                l1, l2, l3, l4 = st.columns([1, 1, 1, 1], vertical_alignment="bottom")
                pick = l1.selectbox(
                    "Location",
                    opts,
                    key=f"loc_{sk}",
                    placeholder="Choose a place",
                    index=opts.index(cur) if cur in names else (len(names) if cur else None),
                    help="Where this session really was. A place from config.toml re-prices the estimate with "
                    "its tariff and session fee; any other name is a label priced at the default price. "
                    "A cost you enter below still wins.",
                )
                label = l2.text_input(
                    "Name",
                    value=cur if cur and cur not in names else "",
                    key=f"locname_{sk}",
                    max_chars=costs.MAX_LOCATION,
                    disabled=pick != other,
                    placeholder="e.g. Ionity A7",
                )
                if (
                    l3.button("Save location", key=f"saveloc_{sk}", width="stretch", disabled=pick is None)
                    and pick is not None
                    and auth.can_edit(DB_PATH)
                ):
                    try:
                        with closing(connect(DB_PATH)) as wdb:
                            costs.set_location(wdb, sk, label if pick == other else pick)
                    except ValueError as e:
                        st.error(str(e))
                    else:
                        st.session_state.pop(f"cost_{sk}", None)  # the amount field shows the new estimate
                        st.rerun()
                if l4.button(
                    "Use detected", key=f"resetloc_{sk}", width="stretch", disabled=not s["location_manual"]
                ) and auth.can_edit(DB_PATH):
                    with closing(connect(DB_PATH)) as wdb:
                        costs.clear_location(wdb, sk)
                    for k in (f"loc_{sk}", f"locname_{sk}", f"cost_{sk}"):
                        st.session_state.pop(k, None)
                    st.rerun()
                c1, c2, c3 = st.columns([2, 1, 1], vertical_alignment="bottom")
                amount = c1.number_input(
                    "Total paid (€)",
                    min_value=0.0,
                    step=0.5,
                    format="%.2f",
                    key=f"cost_{sk}",
                    value=max(0.0, float(s["cost"])) if pd.notna(s["cost"]) and math.isfinite(s["cost"]) else 0.0,
                    help="What you actually paid for this session, fees included. It replaces the estimate here and in the weekly report.",
                )
                if c2.button("Save", key=f"save_{sk}", width="stretch") and auth.can_edit(DB_PATH):
                    with closing(connect(DB_PATH)) as wdb:
                        costs.set_cost(wdb, sk, amount)
                    st.rerun()
                if c3.button(
                    "Use estimate", key=f"reset_{sk}", width="stretch", disabled=not s["manual"]
                ) and auth.can_edit(DB_PATH):
                    with closing(connect(DB_PATH)) as wdb:
                        costs.clear(wdb, sk)
                    st.session_state.pop(f"cost_{sk}", None)
                    st.rerun()
        with st.expander("Table"):
            views.table(sessions)

    with st.expander("Car charging settings"):
        cdb = connect(DB_PATH)
        gt_on = ((charging.latest_payload(cdb, "globalChargeTimer") or {}).get("globalChargeTimer") or {}).get(
            "activated"
        )
        tp, ap = charging.latest_payload(cdb, "targetSoc"), charging.latest_payload(cdb, "ampLimit")
        gt = (charging.latest_payload(cdb, "globalChargeTimer") or {}).get("globalChargeTimer") or {}
        pct = (charging.latest_payload(cdb, "parkingClimateTimer") or {}).get("parkingClimateTimers") or []
        rows = [
            ("Target charge", f"{charging.target_soc(tp):.0f} %" if charging.target_soc(tp) is not None else "—"),
            ("Amp limit", f"{charging.amp_limit(ap):.0f} A" if charging.amp_limit(ap) is not None else "—"),
            (
                "Charge timer",
                (
                    f"{fmt_daily(gt.get('start'))} to {fmt_daily(gt.get('stop'))}, "
                    + ("on" if gt.get("activated") else "off")
                )
                if gt
                else "—",
            ),
        ]
        for t in pct:
            days = ", ".join(d[:3].title() for d in t.get("weekdays") or []) or "one-off"
            rows.append(
                (
                    f"Ready-by timer {int(t.get('index', 0)) + 1}",
                    f"{fmt_daily(t.get('readyAt'))} ({days}), {'on' if t.get('activated') else 'off'}",
                )
            )
        cdb.close()
        st.dataframe(pd.DataFrame(rows, columns=["Setting", "Value"]), hide_index=True, width="stretch")
        if has_saving_tip and not gt_on:
            st.caption(
                ":material/lightbulb: The car's charge timer is off, so charging starts as soon as you plug in. "
                "Turning it on would move charging into the cheap window."
            )
        st.caption(
            "Read from the car; this app never changes settings. Charge locations are not provided for this car."
        )

# ---- battery -------------------------------------------------------------
with tab_batt:
    if battery_v.empty:
        empty("No battery data in this period.", ":material/battery_unknown:")
    else:
        fig = line_chart(
            battery_v.dropna(subset=["batteryChargeLevelPercentage"]),
            "time",
            "batteryChargeLevelPercentage",
            "State of charge",
            "%",
            step=True,
            fill=True,
        )
        fig.update_yaxes(range=[0, 100])
        if xrange:
            fig.update_xaxes(range=xrange)
        p = theme.palette()
        span = (xrange[1] - xrange[0]) if xrange else (battery_v["time"].max() - battery_v["time"].min())
        for _, sess in sessions.tail(40).iterrows():  # shade charging sessions, never thinner than 1/150 of the axis
            fig.add_vrect(
                x0=sess["start"],
                x1=max(sess["end"], sess["start"] + span / 150),
                fillcolor=rgba(p["good"], 0.18),
                line_width=0,
                layer="below",
            )
        st.plotly_chart(fig, width="stretch")
        st.caption("Shaded green: charging sessions.")
        drain = derive.idle_drain(battery_v, all_trips)
        if drain.empty:
            empty("No parked drain measured yet (needs consecutive readings while parked and not charging).")
        else:
            st.plotly_chart(
                bar_chart(drain, "date", "soc_lost_pct", "SoC lost while parked", "% per day", xrange=xrange),
                width="stretch",
            )
            st.caption(
                "Lower bound: readings are event-driven, so slow drain between events is attributed "
                "to the day of the next reading."
            )

# ---- insights ------------------------------------------------------------
with tab_ins:
    cfg_i = config.load()
    rr = insights.real_range(trip_table)
    cap = insights.capacity_trend(sessions)
    month = insights.monthly(sessions, trip_table, cfg_i["co2_g_per_kwh"], LOCAL_TZ)
    this = month.iloc[-1] if not month.empty else None
    c = st.columns(4)
    c[0].metric(
        "Real-world range",
        f"{rr['range_100_km']:.0f} km" if rr else "—",
        border=True,
        help="Km driven per % of SoC on your trips, extrapolated to 100 %. Needs trips with a SoC drop of 2 % or more.",
    )
    c[1].metric(
        "Energy per charge",
        f"{cap['capacity_kwh'].median():.0f} kWh" if len(cap) else "—",
        border=True,
        help="Energy for a full 0-100 % charge: median over charge sessions that added 10 % or more, measured at the charger (includes losses, "
        "so above the usable battery size).",
    )
    cost100 = this["cost_per_100km"] if this is not None else float("nan")
    c[2].metric(
        "Cost per 100 km",
        f"€{cost100:.2f}" if pd.notna(cost100) else "—",
        border=True,
        help="Latest month in the period: charging cost divided by km driven. Needs priced sessions and trips.",
    )
    if cfg_i["co2_g_per_kwh"] is None:
        c[3].metric("CO2", "—", border=True, help="Set CO2_G_PER_KWH or [co2] g_per_kwh in config.toml to enable.")
    else:
        g = this["co2_g_per_km"] if this is not None else float("nan")
        c[3].metric(
            "CO2",
            f"{g:.0f} g/km" if pd.notna(g) else "—",
            border=True,
            help=f"Charged energy x {cfg_i['co2_g_per_kwh']} g/kWh, per km driven (latest month).",
        )
    if len(cap):
        fig = line_chart(cap, "start", "capacity_kwh", "Energy per full charge, by session", "kWh", mode="markers")
        fig.update_traces(
            customdata=cap[["kwh_from_power", "soc_start", "soc_end"]],
            hovertemplate=(  # how each dot is worked out
                "%{x|%d %b %H:%M}<br><b>%{y:.0f} kWh</b> for a full 0-100 % charge<br>"
                "%{customdata[0]:.1f} kWh charged, SoC %{customdata[1]:.0f} → %{customdata[2]:.0f} %, scaled to 100 %<br>"
                "Measured at the charger: includes charging losses<extra></extra>"
            ),
            selector=dict(type="scatter"),
        )
        fig.update_layout(hovermode="closest")  # one session per tooltip, not a unified date header
        fig.add_hline(
            y=battery_kwh(),
            line=dict(color=theme.palette()["baseline"], width=1, dash="dot"),
            annotation_text="usable battery",
            annotation_position="bottom right",
            annotation_font_color=theme.palette()["muted"],
        )
        st.plotly_chart(fig, width="stretch")  # independent sessions: dots, not a line
    else:
        empty(
            "Capacity estimates need a charge session that adds at least 10 % of SoC.",
            ":material/battery_charging_full:",
        )
    window = now_local - pd.Timedelta(days=min(period_days or 14, 14))
    seg = insights.state_segments(
        data["availability"], derive.charge_sessions(battery, battery_kwh()), pd.Timestamp.now(tz=LOCAL_TZ)
    )
    if not seg.empty:
        seg = seg[seg["end"] >= window]  # not clipped: the tooltip shows a drive's full length
    if seg.empty:
        empty("No state changes in the last 14 days.", ":material/timeline:")
    else:
        st.plotly_chart(
            activity_grid_chart(insights.activity_grid(seg, LOCAL_TZ), window.normalize(), now_local.normalize()),
            width="stretch",
        )
        st.caption(
            "Each cell is one hour: blank when parked. "
            "Colour deepens with the minutes. Events arrive only when the mode changes."
        )
    if not month.empty:
        st.subheader("By month")
        views.table(month)

# ---- path ----------------------------------------------------------------
with tab_path:
    with closing(connect(DB_PATH)) as ldb:
        saved_labels = path.load_labels(ldb)
    path.render(trip_table, location, config.load(), period_days, LOCAL_TZ, saved_labels, DB_PATH)

# ---- air quality ---------------------------------------------------------
with tab_air:
    air = derive.air_quality(data["preCleaning"])
    if not air.empty:
        air["time"] = air["time"].dt.tz_convert(LOCAL_TZ)
    air_v = air[air["time"] >= cutoff] if period_days and not air.empty else air
    if air.empty:
        empty("No air quality readings yet. They arrive with the car's pre-cleaning measurements.", ":material/air:")
    else:
        last = air.iloc[-1]
        cfg_a = config.load()
        status = config.air_status(cfg_a, last["pm25"])
        c = st.columns(4)
        c[0].metric(
            "PM2.5",
            f"{last['pm25']:.0f}" if pd.notna(last["pm25"]) else "—",
            border=True,
            delta=f"{views.AIR_LABEL[status]} (limits {cfg_a['air']['good']} and {cfg_a['air']['moderate']})"
            if status
            else None,
            delta_color="normal" if status == "good" else "inverse" if status == "high" else "off",
            delta_arrow="off",
            help="Fine particles in the cabin. The API does not give the unit; assumed µg/m³. Good, Moderate and High "
            "follow the WHO 2021 guideline values and can be changed with AIR_GOOD / AIR_MODERATE or under [air] in config.toml.",
        )
        c[1].metric(
            "Car's air index",
            f"{last['aqi']:.0f}" if pd.notna(last["aqi"]) else "—",
            border=True,
            help="The car's own score. Its scale is undocumented and it tracks PM2.5 (about 1.4 times higher in the "
            "stored readings), so it is not judged here.",
        )
        if pd.notna(last["last_cycle"]):
            ago = pd.Timestamp.now(tz=LOCAL_TZ) - last["last_cycle"]
            c[2].metric(
                "Last pre-cleaning",
                f"{ago.days} d ago" if ago.days else f"{int(ago.total_seconds() // 3600)} h ago",
                border=True,
                help=f"Completed {last['last_cycle']:%d %b %H:%M}. Cabin air purification run through the ventilation filter "
                "before driving (started manually in the car or app, or automatically after parking preconditioning).",
            )
            c[3].metric(
                "Cycle valid",
                "Yes" if last["cycle_valid"] else "No",
                border=True,
                help="The car's own flag (lastCycleValid) for whether the last pre-cleaning cycle counts as valid. "
                "Polestar does not document the exact rule — likely whether it finished uninterrupted and has not expired.",
            )
        st.caption(
            f"Last reading {last['time']:%d %b %H:%M}. {len(air)} reading(s) stored. The car measures only now and then, "
            "so these are spot readings, not a continuous record."
        )
        pm = air_v.dropna(subset=["pm25"])
        if len(pm) < 2:
            empty(
                "Trends appear once a few readings are stored (the car reports after each measurement).",
                ":material/hourglass_empty:",
            )
        else:
            fig = line_chart(pm, "time", "pm25", "PM2.5 readings", "PM2.5", mode="markers")
            fig.update_traces(
                hovertemplate="%{x|%d %b %H:%M}<br>%{y:.0f} PM2.5<extra></extra>",  # ring keeps stacked dots apart
                marker=dict(opacity=0.85, line=dict(width=2, color=theme.palette()["surface"])),
            )
            fig = views.air_bands(fig, cfg_a, float(pm["pm25"].max()))
            if xrange:
                fig.update_xaxes(range=xrange)
            st.plotly_chart(fig, width="stretch")
        daily = derive.air_daily(air_v, LOCAL_TZ)
        if daily["pm25_max"].notna().sum() >= 2:
            st.plotly_chart(views.air_daily_chart(daily, cfg_a, xrange), width="stretch")
        if not daily.empty:
            st.subheader(
                "Daily summary",
                help="Per-day rollup of the car's spot cabin air readings (PM2.5 and the car's own air index).",
            )
            views.table(daily.sort_values("date", ascending=False))
        cycles = derive.cleaning_cycles(air)
        if not cycles.empty:
            st.subheader(
                "Pre-cleaning cycles",
                help="Completed cabin air purification cycles (CleanZone®). Runs the fan through the cabin filter "
                "before driving, either started manually or automatically after parking preconditioning.",
            )
            cycles["completed"] = cycles["completed"].dt.tz_convert(LOCAL_TZ)
            views.table(cycles)

# ---- data ----------------------------------------------------------------
with tab_data:
    # API domains always; others (the Car Stats Viewer webhook's) once they have rows
    all_domains = [*DOMAINS, *sorted(set(counts) - set(DOMAINS))]
    df = pd.DataFrame(
        [(d, *counts.get(d, (0, None))) for d in all_domains], columns=["domain", "snapshots", "last event"]
    )
    df["last event"] = pd.to_datetime(df["last event"], unit="s", utc=True).dt.tz_convert(LOCAL_TZ)
    st.dataframe(df, hide_index=True, width="stretch")
    st.caption("Events are pushed only when a value changes, so quiet domains can be hours old.")
    domain = st.selectbox(
        "Latest raw payload",
        all_domains,
        help="Most recent raw JSON snapshot stored for this telemetry domain (VIN removed).",
    )
    with closing(connect(DB_PATH)) as ddb:
        raw = charging.latest_payload(ddb, domain)
    if raw is not None:
        raw.pop("vin", None)
        st.json(raw)

# ---- users ---------------------------------------------------------------
if IS_ADMIN:
    with tabs["Users"], closing(connect(DB_PATH)) as udb:
        me = auth.user_email()
        notice = st.session_state.pop("users_notice", None)
        if notice:
            level, msg = notice
            if level == "success":
                st.success(msg, icon=":material/check_circle:")
            elif level == "error":
                st.error(msg, icon=":material/error:")
            else:
                st.info(msg, icon=":material/info:")

        with st.form("invite_user", clear_on_submit=True, border=True):
            c1, c2, c3 = st.columns([3, 1, 1], vertical_alignment="bottom")
            email_in = c1.text_input("Email", placeholder="name@example.com", max_chars=auth.MAX_EMAIL)
            make_admin = c2.checkbox(
                "Admin",
                help="Admins can edit session locations and costs, name places, generate reports, and manage users. Viewers have read-only access.",
            )
            if c3.form_submit_button("Add user", width="stretch") and auth.can_edit(DB_PATH):
                try:
                    saved_email = auth.upsert_user(udb, email_in, is_admin=make_admin, actor_email=me)
                except ValueError as e:
                    st.error(str(e))
                else:
                    st.session_state["users_notice"] = ("success", f"Added {saved_email}.")
                    st.rerun()
            st.caption(
                "Added users can sign in with your OIDC provider using this email. Share the dashboard URL with them."
            )

        boot = sorted(auth.bootstrap_admins())
        db_users = [u for u in auth.list_users(udb) if u["email"] not in boot]
        st.subheader(
            "Allowed users",
            help="Users allowed to sign in via OIDC. Entries marked Admin · config come from config.toml or ADMIN_EMAILS and cannot be edited here.",
        )
        for b_email in boot:
            with st.container(border=True):
                c1, c2 = st.columns([4, 1], vertical_alignment="center")
                c1.markdown(b_email + (" · you" if b_email == me else ""))
                c2.markdown(":gray-badge[Admin · config]")
        for u in db_users:
            with st.container(border=True):
                c1, c2, c3 = st.columns([3, 1, 1], vertical_alignment="center")
                c1.markdown(u["email"] + (" · you" if u["email"] == me else ""))
                c1.caption(("Admin" if u["is_admin"] else "Viewer") + f" · added {u['added_at'][:10]}")
                role_btn = "Revoke admin" if u["is_admin"] else "Make admin"
                if c2.button(
                    role_btn, key=f"user_role_{u['email']}", disabled=(u["email"] == me), width="stretch"
                ) and auth.can_edit(DB_PATH):
                    try:
                        auth.upsert_user(udb, u["email"], is_admin=not u["is_admin"], actor_email=me)
                    except ValueError as e:
                        st.error(str(e))
                    else:
                        new_role = "viewer" if u["is_admin"] else "admin"
                        st.session_state["users_notice"] = ("success", f"Updated {u['email']} to {new_role}.")
                        st.rerun()
                if c3.button(
                    "Remove", key=f"user_rm_{u['email']}", disabled=(u["email"] == me), width="stretch"
                ) and auth.can_edit(DB_PATH):
                    try:
                        auth.remove_user(udb, u["email"], actor_email=me)
                    except ValueError as e:
                        st.error(str(e))
                    else:
                        st.session_state["users_notice"] = ("success", f"Removed {u['email']}.")
                        st.rerun()
        if not db_users:
            st.caption("No invited users yet.")

# ---- settings ------------------------------------------------------------
if IS_ADMIN:
    with tabs["Settings"]:
        with closing(connect(DB_PATH)) as sdb:
            ui_overrides = settings.load_overrides(sdb)
            db_vins = [r[0] for r in sdb.execute("SELECT DISTINCT vin FROM snapshots ORDER BY vin").fetchall()]
            saved_place_labels = path.load_labels(sdb)
        coord_presets = []
        if not location.empty and "coordinate.latitude" in location and "coordinate.longitude" in location:
            valid_pos = location.dropna(subset=["coordinate.latitude", "coordinate.longitude"])
            if not valid_pos.empty:
                last_pos = valid_pos.iloc[-1]
                coord_presets.append(
                    (
                        "Car's last position",
                        float(last_pos["coordinate.latitude"]),
                        float(last_pos["coordinate.longitude"]),
                    )
                )
        _, known_places, _ = path.label_positions(location, CFG, saved_place_labels)
        for place_name, (plat, plon) in sorted(known_places.items()):
            coord_presets.append((place_name, float(plat), float(plon)))
        settings_ui.render(DB_PATH, CFG, config.load_base(), ui_overrides, vins=db_vins, coord_presets=coord_presets)
