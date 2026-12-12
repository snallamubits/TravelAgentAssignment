"""
app.py - Streamlit UI for the open-source Flight Deal Tracking Agent.

    streamlit run app.py        (or double-click start_ui.bat)

All parameters are saved to SQLite (data/flights.db) so the background worker
(worker.py) always uses the latest settings.
"""

from __future__ import annotations

import os
import re
from datetime import date, datetime, time as dtime

import altair as alt
import pandas as pd
import streamlit as st

import airport_suggester as aps
import database as db
import notifier
import scraper
import worker

st.set_page_config(page_title="Flight Deal Tracker", page_icon="✈️", layout="wide")
db.init_db()

LOCAL_TZ = datetime.now().astimezone().tzinfo
CURRENCIES = ["CAD", "USD", "INR", "EUR", "GBP"]


# =========================================================================== #
# Helpers
# =========================================================================== #
def parse_codes(text: str) -> tuple[list[str], list[str]]:
    """'yhm, buf  DTW' -> (['YHM','BUF','DTW'], invalid)"""
    valid, invalid = [], []
    for tok in re.split(r"[\s,;]+", (text or "").upper()):
        if not tok:
            continue
        if len(tok) == 3 and tok.isalpha() and aps.get_airport(tok):
            if tok not in valid:
                valid.append(tok)
        else:
            invalid.append(tok)
    return valid, invalid


def to_time(s: str, default: dtime) -> dtime:
    try:
        return datetime.strptime(s, "%H:%M").time()
    except (TypeError, ValueError):
        return default


def fmt_min(m) -> str:
    if m is None or pd.isna(m):
        return "-"
    m = int(m)
    return f"{m // 60}h {m % 60:02d}m"


def worker_state() -> dict:
    s = db.get_status()
    hb = s.get("heartbeat") or {}
    running, age = False, None
    if hb.get("time"):
        try:
            age = (datetime.now() - datetime.fromisoformat(hb["time"])).total_seconds()
            running = age < 90
        except ValueError:
            pass
    return {"running": running, "age": age, "heartbeat": hb, "last_run": s.get("last_run"),
            "current_run": s.get("current_run"), "run_requested": s.get("run_requested"),
            "last_error": s.get("last_error")}


def estimate_minutes(cfg: dict, n_queries: int) -> float:
    avg_delay = (float(cfg["request_delay_min"]) + float(cfg["request_delay_max"])) / 2
    per = avg_delay + (12 if cfg.get("fetch_mode") == "playwright" else 3)
    factor = 1.5 if cfg.get("verify_return_leg") else 1.0  # return-leg checks only for promising queries
    return n_queries * per * factor / 60


def itineraries_df(rows: list[dict]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame()
    recs = []
    for r in rows:
        lays = r.get("layovers") or []
        ret = r.get("return_info") or {}
        recs.append({
            "Status": "✅ Deal" if r["qualifies"] else f"✖ {r.get('reject_reason') or ''}",
            "Origin": r["origin"],
            "Destination": r["destination"],
            "Return from": r.get("return_from") or r["destination"],
            "Trip": "Multi-city" if r["trip_type"] == "multi_city" else "Round trip",
            "Outbound": r["depart_date"],
            "Return": r.get("return_date"),
            "Departs": r.get("depart_time"),
            "Arrives": r.get("arrive_time"),
            "Airline(s)": r.get("airlines"),
            "Stops": r.get("stops"),
            "Layovers": " · ".join(
                f"{l.get('city') or l.get('airport')} {fmt_min(l.get('minutes'))}"
                + (" 🌙" if l.get("overnight") else "") for l in lays) or "-",
            "Longest layover (h)": round((r.get("max_layover_min") or 0) / 60, 2),
            "Travel time": fmt_min(r.get("duration_min")),
            "Travel (h)": round((r.get("duration_min") or 0) / 60, 1),
            "Price": r.get("price"),
            "Cur": r.get("currency"),
            "Return leg": {1: "✓ compliant", 0: "✖ none"}.get(r.get("return_ok"), "-")
            + (f" ({ret.get('airlines')})" if ret.get("ok") else ""),
            "Book": r.get("url"),
            "Checked": pd.to_datetime(r["checked_at"], utc=True).tz_convert(LOCAL_TZ).strftime("%Y-%m-%d %H:%M"),
        })
    return pd.DataFrame(recs)


@st.cache_data(show_spinner=False, ttl=3600)
def cached_suggestions(home, dests, max_drive, t2km, border, include_intl, overrides_items):
    return aps.suggest_nearby(home, list(dests), max_drive_hours=max_drive, tier2_max_km=t2km,
                              border_wait_hours=border, drive_overrides=dict(overrides_items),
                              include_international_named=include_intl)


cfg = db.get_config()

# =========================================================================== #
# Sidebar - editable search parameters
# =========================================================================== #
with st.sidebar:
    st.header("✈️ Search parameters")
    with st.form("params_form"):
        home_in = st.text_input("Primary origin (IATA or city)", value=cfg["home_airport"],
                                help="e.g. YYZ or Toronto. Nearby airports are suggested in the 'Nearby Origins' tab.")
        include_home = st.checkbox("Search from primary origin too", value=cfg["include_home_airport"])

        st.markdown("**Destinations**")
        dest_options = sorted(set(["MAA", "BLR", "HYD", "BOM", "DEL", "COK", "TRV", "CJB", "CCU"] + cfg["destinations"]))
        dests = st.multiselect("Destinations", dest_options, default=cfg["destinations"],
                               format_func=aps.airport_label, label_visibility="collapsed")
        extra_dests = st.text_input("Add destination IATA codes", placeholder="e.g. HYD, COK")

        st.markdown("**Trip type & stops**")
        trip_type = st.radio("Trip type", ["round_trip", "multi_city"], horizontal=True,
                             index=0 if cfg["trip_type"] == "round_trip" else 1,
                             format_func=lambda x: "Round-trip" if x == "round_trip" else "Multi-city")
        open_jaw = st.checkbox("Multi-city: allow returning from a different destination (open-jaw)",
                               value=cfg["open_jaw"])
        enforce_stops = st.toggle("Require minimum number of stops", value=cfg["enforce_min_stops"],
                                  help="Turn off to relax the rule and also accept non-stop / 1-stop flights.")
        min_stops = st.number_input("Minimum stops", 1, 4, int(cfg["min_stops"]), disabled=False)

        st.markdown("**Outbound**")
        out_date = st.date_input("Outbound date", value=date.fromisoformat(cfg["outbound_date"]))
        c1, c2 = st.columns(2)
        dep_after = c1.time_input("Depart after", value=to_time(cfg["depart_after"], dtime(17, 0)))
        dep_before = c2.time_input("Depart before", value=to_time(cfg["depart_before"], dtime(23, 59)))

        st.markdown("**Return window**")
        c3, c4 = st.columns(2)
        ret_start = c3.date_input("From", value=date.fromisoformat(cfg["return_start"]))
        ret_end = c4.date_input("To", value=date.fromisoformat(cfg["return_end"]))
        ret_step = st.number_input("Check every N days in window", 1, 7, int(cfg["return_step_days"]))
        verify_ret = st.checkbox("Verify return leg also has ≥ min stops & short layovers",
                                 value=cfg["verify_return_leg"])

        st.markdown("**Constraints**")
        max_lay = st.slider("Max layover per stop (hours, strictly less than)", 1.0, 12.0,
                            float(cfg["max_layover_hours"]), 0.5)
        c5, c6 = st.columns([2, 1])
        max_price = c5.number_input("Max price (strictly less than)", 100.0, 20000.0, float(cfg["max_price"]), 50.0)
        currency = c6.selectbox("Currency", CURRENCIES, index=CURRENCIES.index(cfg["currency"])
                                if cfg["currency"] in CURRENCIES else 0)
        saved = st.form_submit_button("💾 Save parameters", type="primary", width="stretch")

    if saved:
        errors = []
        home_ap = aps.resolve_airport(home_in)
        if not home_ap:
            errors.append(f"Unknown primary origin '{home_in}'.")
        more, bad = parse_codes(extra_dests)
        if bad:
            errors.append(f"Unknown destination code(s): {', '.join(bad)}")
        all_dests = list(dict.fromkeys(dests + more))
        if not all_dests:
            errors.append("Pick at least one destination.")
        if ret_end < ret_start:
            errors.append("Return window end is before its start.")
        if ret_start <= out_date:
            errors.append("Return window must start after the outbound date.")
        if errors:
            for e in errors:
                st.error(e)
        else:
            db.save_config({
                "home_airport": home_ap["iata"], "include_home_airport": include_home,
                "destinations": all_dests, "trip_type": trip_type, "open_jaw": open_jaw,
                "enforce_min_stops": enforce_stops, "min_stops": int(min_stops),
                "outbound_date": out_date.isoformat(), "depart_after": dep_after.strftime("%H:%M"),
                "depart_before": dep_before.strftime("%H:%M"), "return_start": ret_start.isoformat(),
                "return_end": ret_end.isoformat(), "return_step_days": int(ret_step),
                "verify_return_leg": verify_ret, "max_layover_hours": float(max_lay),
                "max_price": float(max_price), "currency": currency,
            })
            st.success("Saved.")
            st.rerun()

    with st.expander("⚙️ Scheduler & scraping"):
        with st.form("sched_form"):
            interval = st.number_input("Check every (hours)", 0.5, 72.0, float(cfg["check_interval_hours"]), 0.5)
            fetch_mode = st.selectbox(
                "Fetch mode", ["auto", "http", "playwright"], index=["auto", "http", "playwright"].index(cfg["fetch_mode"]),
                help="auto = headless Chromium via Playwright when installed (Google renders results with "
                     "JavaScript), otherwise plain HTTP. 'http' alone usually returns no results today.")
            d1, d2 = st.columns(2)
            dmin = d1.number_input("Min delay (s)", 1.0, 60.0, float(cfg["request_delay_min"]), 0.5)
            dmax = d2.number_input("Max delay (s)", 1.0, 120.0, float(cfg["request_delay_max"]), 0.5)
            retries = st.number_input("Retries per request", 1, 6, int(cfg["max_retries"]))
            alerts_on = st.checkbox("Send e-mail alerts", value=cfg["alerts_enabled"])
            if st.form_submit_button("Save scheduler settings", width="stretch"):
                db.save_config({"check_interval_hours": float(interval), "fetch_mode": fetch_mode,
                                "request_delay_min": float(min(dmin, dmax)),
                                "request_delay_max": float(max(dmin, dmax)),
                                "max_retries": int(retries), "alerts_enabled": alerts_on})
                st.success("Saved - the worker picks this up within 30 s.")
                st.rerun()
        st.caption("Playwright: " + ("✅ installed" if scraper.playwright_available() else
                   "❌ missing - run `venv\\Scripts\\python -m pip install playwright` and "
                   "`venv\\Scripts\\python -m playwright install chromium`"))


# =========================================================================== #
# Header + worker status
# =========================================================================== #
ws = worker_state()
h1, h2 = st.columns([3, 2])
h1.title("Flight Deal Tracker")
h1.caption("Open-source Google Flights tracker · multi-stop only · SQLite history · e-mail alerts")
with h2:
    if ws["running"]:
        nxt = ws["heartbeat"].get("next_run")
        nxt_txt = datetime.fromisoformat(nxt).strftime("%a %H:%M") if nxt else "-"
        busy = " · 🔄 searching now" if ws["current_run"] else ""
        st.success(f"🟢 Background worker running (pid {ws['heartbeat'].get('pid')}) · next check {nxt_txt}{busy}")
    else:
        st.warning("🔴 Background worker not running - start it with **start_worker.bat** "
                   "(or Task Scheduler) so checks continue when this tab is closed.")
    lr = ws["last_run"]
    if lr:
        st.caption(f"Last run #{lr['run_id']} ({lr['source']}) finished {lr['finished'].replace('T', ' ')}: "
                   f"{lr['flights']} flights, {lr['deals']} deals, {lr['alerts_sent']} alerted, {lr['errors']} errors")

tab_dash, tab_near, tab_res, tab_trend, tab_mail = st.tabs(
    ["🏠 Dashboard", "📍 Nearby Origins", "📋 Results", "📈 Price Trends", "✉️ Email & Worker"])

# =========================================================================== #
# Dashboard
# =========================================================================== #
with tab_dash:
    origins = scraper.search_origins(cfg)
    plan = scraper.build_plan(cfg)

    st.subheader("Active search rules")
    m = st.columns(6)
    m[0].metric("Origins", len(origins))
    m[1].metric("Destinations", ", ".join(cfg["destinations"]))
    m[2].metric("Stops", f"≥ {cfg['min_stops']}" if cfg["enforce_min_stops"] else "any")
    m[3].metric("Max layover", f"< {cfg['max_layover_hours']:g} h")
    m[4].metric("Max price", f"< {cfg['currency']} {cfg['max_price']:,.0f}")
    m[5].metric("Queries / run", len(plan), help=f"≈ {estimate_minutes(cfg, len(plan)):.0f} min per run with polite delays")

    st.markdown(
        f"- **Trip:** {'Multi-city' + (' (open-jaw)' if cfg['open_jaw'] else '') if cfg['trip_type'] == 'multi_city' else 'Round-trip'}\n"
        f"- **Outbound:** {cfg['outbound_date']}, departing {cfg['depart_after']}–{cfg['depart_before']} local time\n"
        f"- **Return window:** {cfg['return_start']} → {cfg['return_end']} (every {cfg['return_step_days']} day(s))"
        f"{' · return leg verified' if cfg['verify_return_leg'] else ''}\n"
        f"- **Origins:** " + ", ".join(f"`{o}`" for o in origins))
    if len(plan) > 120:
        st.info(f"{len(plan)} queries per run is a lot. To keep Google happy, consider fewer origins or "
                f"checking every 2nd day of the return window.")

    st.divider()
    b1, b2, _ = st.columns([1, 1, 2])
    run_now = b1.button("▶️ Run Search Now", type="primary", width="stretch",
                        help="Runs here, in this browser session (keep the tab open until it finishes).")
    ask_worker = b2.button("📨 Ask worker to run now", width="stretch", disabled=not ws["running"],
                           help="The background worker starts a run within ~30 s; you can close the tab.")
    if ask_worker:
        db.request_worker_run()
        st.toast("Requested - the worker will start within 30 seconds.")
    if run_now:
        if ws["current_run"]:
            st.warning("The worker is already running a search; results will appear when it finishes.")
        else:
            bar = st.progress(0.0, text="Starting…")

            def _progress(i, n, label):
                bar.progress(min(i / max(n, 1), 1.0), text=f"Query {i}/{n}: {label}")

            with st.spinner("Searching Google Flights politely (with delays between queries)…"):
                res = worker.execute_search_cycle("manual-ui", cfg=cfg, progress=_progress)
            bar.empty()
            if res["status"] == "ok":
                st.success(f"Done: {res['queries']} queries, {res['flights']} flights parsed, "
                           f"**{res['deals']} qualifying deals** ({res['new_deals']} new, {res['alerts_sent']} e-mailed).")
            elif res["status"] == "busy":
                st.warning(res["message"])
            elif res["status"] == "blocked":
                st.error(f"Stopped early after {res['queries']} queries: {scraper.BLOCK_HINT} "
                         f"Results gathered before the stop were saved ({res['deals']} deals).")
            else:
                st.error(f"Run finished with problems: {res.get('message') or ''}")
            if res.get("alert_message"):
                st.warning(res["alert_message"])
            for e in (res.get("errors") or [])[:8]:
                st.caption(f"⚠️ {e}")

    st.subheader("Best deals from the latest run")
    latest = db.get_latest_run_id()
    deals = db.get_itineraries(run_id=latest, qualifying_only=True) if latest else []
    if deals:
        df = itineraries_df(deals).sort_values("Price").head(10)
        st.dataframe(df[["Origin", "Destination", "Return from", "Return", "Departs", "Airline(s)", "Stops",
                         "Layovers", "Travel time", "Price", "Cur", "Book"]],
                     hide_index=True, width="stretch",
                     column_config={"Book": st.column_config.LinkColumn("Book", display_text="Google Flights"),
                                    "Price": st.column_config.NumberColumn(format="%.0f")})
    else:
        st.caption("No qualifying deals yet. Run a search, or relax the constraints in the sidebar.")

# =========================================================================== #
# Nearby origin suggester
# =========================================================================== #
with tab_near:
    home_ap = aps.get_airport(cfg["home_airport"])
    st.subheader(f"Nearby origins for {cfg['home_airport']} - {home_ap['name'] if home_ap else ''}")

    o1, o2, o3, o4 = st.columns([1, 1, 1, 1.4])
    max_drive = o1.number_input("Tier 1 max drive (h)", 1.0, 10.0, float(cfg["max_drive_hours"]), 0.5)
    t2km = o2.number_input("Tier 2 max distance (km)", 200, 2000, int(cfg["tier2_max_km"]), 50)
    border = o3.number_input("Border wait (h)", 0.0, 3.0, float(cfg["border_wait_hours"]), 0.25)
    include_intl = o4.checkbox("Also consider any airport named 'International'", value=False,
                               help="Adds airports outside the curated commercial list - some have no scheduled service.")
    if (max_drive, t2km, border) != (cfg["max_drive_hours"], cfg["tier2_max_km"], cfg["border_wait_hours"]):
        db.save_config({"max_drive_hours": float(max_drive), "tier2_max_km": int(t2km), "border_wait_hours": float(border)})

    overrides = db.get_drive_cache(cfg["home_airport"])
    r1, r2 = st.columns([1, 3])
    if r1.button("🛣️ Refine with real road times (OSRM)", help="One request to the free open-source OSRM "
                 "router; results cached locally for 90 days. Fixes lake detours the straight-line estimate misses."):
        with st.spinner("Asking OSRM for road drive times…"):
            try:
                cands = aps.osrm_candidates(cfg["home_airport"], t2km, include_intl)
                fresh = aps.fetch_osrm_drive_times(cfg["home_airport"], cands)
                db.save_drive_cache(cfg["home_airport"], fresh)
                st.toast(f"Cached road times for {len(fresh)} airports.")
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error(f"OSRM lookup failed ({exc}) - keeping offline estimates.")
    r2.caption(f"Drive times: {'**OSRM road times** for ' + str(len(overrides)) + ' airports' if overrides else '**offline estimate**'}"
               f" (straight-line × {aps.ROAD_FACTOR} at {aps.AVG_SPEED_KMH:.0f} km/h when no road time) "
               f"+ {border:g} h border wait when crossing CA↔US. Ranked by total route distance "
               f"Home → hub → destination.")

    try:
        sug = cached_suggestions(cfg["home_airport"], tuple(cfg["destinations"]), float(max_drive), float(t2km),
                                 float(border), include_intl, tuple(sorted(overrides.items())))
    except ValueError as exc:
        st.error(str(exc))
        sug = None

    selected = set(cfg["selected_origins"])
    edited = {}
    if sug:
        direct_txt = " · ".join(f"{k}: {v:,} km" for k, v in sug["home"]["direct_km"].items())
        st.caption(f"Direct great-circle distance from {sug['home']['iata']}: {direct_txt}")
        for tier_key, title, hint in [
            ("tier1", "Tier 1 - Driving-distance airports", f"≤ {max_drive:g} h drive"),
            ("tier2", "Tier 2 - Major international positioning hubs", f"short flight / long drive, ≤ {t2km} km"),
        ]:
            st.markdown(f"#### {title}  \n<span style='color:gray'>{hint}</span>", unsafe_allow_html=True)
            items = sug[tier_key]
            if not items:
                st.caption("None found with the current settings.")
                continue
            tdf = pd.DataFrame([{
                "Include": s["iata"] in selected,
                "Rank": i,
                "IATA": s["iata"],
                "Airport": s["name"],
                "City": s["city"],
                "Prov/State": s["region"],
                "Country": s["country"],
                "Straight-line km": s["gc_km"],
                "Positioning": s["positioning"],
                "Drive source": s["drive_source"],
                "Best destination": s["best_dest"],
                "Total route km": s["total_route_km"],
                "Extra vs. direct km": s["detour_km"],
                **{f"Route km → {k}": v for k, v in s["per_dest_km"].items()},
            } for i, s in enumerate(items, start=1)])
            edited[tier_key] = st.data_editor(
                tdf, key=f"editor_{tier_key}_{cfg['home_airport']}", hide_index=True, width="stretch",
                disabled=[c for c in tdf.columns if c != "Include"],
                column_config={"Include": st.column_config.CheckboxColumn("Include", help="Search from this airport"),
                               "Straight-line km": st.column_config.NumberColumn(format="%d"),
                               "Total route km": st.column_config.NumberColumn(format="%d")})

        with st.expander("🗺️ Map"):
            pts = [{"lat": sug["home"]["lat"], "lon": sug["home"]["lon"], "color": "#d62728", "size": 9000}]
            for s in sug["tier1"]:
                pts.append({"lat": s["lat"], "lon": s["lon"], "color": "#1f77b4", "size": 5000})
            for s in sug["tier2"]:
                pts.append({"lat": s["lat"], "lon": s["lon"], "color": "#ff7f0e", "size": 5000})
            st.map(pd.DataFrame(pts), latitude="lat", longitude="lon", color="color", size="size")
            st.caption("🔴 home · 🔵 Tier 1 · 🟠 Tier 2")

    custom_txt = st.text_input("Add custom origin IATA codes (any airport)", value=", ".join(cfg["custom_origins"]),
                               placeholder="e.g. YOW, CLE")
    if st.button("💾 Save origin selection", type="primary"):
        chosen = []
        for tdf in edited.values():
            chosen += tdf.loc[tdf["Include"], "IATA"].tolist()
        # keep previously-selected airports that are no longer displayed (e.g. tier settings changed)
        shown = {c for tdf in edited.values() for c in tdf["IATA"]}
        chosen += [c for c in cfg["selected_origins"] if c not in shown]
        custom, bad = parse_codes(custom_txt)
        if bad:
            st.error(f"Unknown code(s): {', '.join(bad)}")
        else:
            db.save_config({"selected_origins": list(dict.fromkeys(chosen)), "custom_origins": custom})
            st.success(f"Saved {len(set(chosen)) + len(custom)} extra origin(s).")
            st.rerun()

# =========================================================================== #
# Results
# =========================================================================== #
with tab_res:
    f1, f2, f3 = st.columns([1.2, 1, 2])
    scope = f1.selectbox("Show", ["Latest run", "Last 7 days", "Last 30 days", "All history"])
    only_deals = f2.checkbox("Only qualifying deals", value=True)
    if scope == "Latest run":
        rows = db.get_itineraries(run_id=db.get_latest_run_id(), qualifying_only=only_deals) \
            if db.get_latest_run_id() else []
    else:
        days = {"Last 7 days": 7, "Last 30 days": 30, "All history": None}[scope]
        rows = db.get_itineraries(qualifying_only=only_deals, since_days=days)
    df = itineraries_df(rows)
    if df.empty:
        st.info("No results yet for this view.")
    else:
        org_filter = f3.multiselect("Origin filter", sorted(df["Origin"].unique()))
        if org_filter:
            df = df[df["Origin"].isin(org_filter)]
        st.caption(f"{len(df)} itineraries · click a column header to sort")
        st.dataframe(
            df.sort_values(["Price"]), hide_index=True, width="stretch", height=560,
            column_config={
                "Book": st.column_config.LinkColumn("Book", display_text="Google Flights"),
                "Price": st.column_config.NumberColumn(format="%.0f"),
                "Longest layover (h)": st.column_config.NumberColumn(format="%.1f"),
            })
        st.download_button("⬇️ Download CSV", df.to_csv(index=False).encode("utf-8"),
                           file_name=f"flight_results_{datetime.now():%Y%m%d_%H%M}.csv", mime="text/csv")

# =========================================================================== #
# Price trends
# =========================================================================== #
with tab_trend:
    t1, t2 = st.columns([1, 2])
    days = t1.selectbox("Period", [7, 14, 30, 90, 365], index=2, format_func=lambda d: f"Last {d} days")
    basis = t2.radio("Price basis", ["Cheapest fare meeting stop/layover/time rules", "Cheapest fare of any kind"],
                     horizontal=True)
    hist = db.get_itineraries(since_days=days)
    hdf = pd.DataFrame(hist)
    if hdf.empty:
        st.info("No price history yet - trends appear after a few runs.")
    else:
        if basis.startswith("Cheapest fare meeting"):
            reason = hdf["reject_reason"].fillna("")
            hdf = hdf[(hdf["qualifies"] == 1) | reason.str.startswith("price")]
        hdf = hdf.dropna(subset=["price"])
        if hdf.empty:
            st.info("No fares match this basis yet.")
        else:
            hdf["checked"] = pd.to_datetime(hdf["checked_at"], utc=True).dt.tz_convert(LOCAL_TZ).dt.tz_localize(None)
            hdf["route"] = hdf["origin"] + " → " + hdf["destination"]
            trend = hdf.groupby(["run_id", "route"], as_index=False).agg(checked=("checked", "min"),
                                                                       price=("price", "min"))
            routes = sorted(trend["route"].unique())
            pick = st.multiselect("Routes", routes, default=routes[:8])
            trend = trend[trend["route"].isin(pick)]
            line = alt.Chart(trend).mark_line(point=True, strokeWidth=2).encode(
                x=alt.X("checked:T", title="Checked at"),
                y=alt.Y("price:Q", title=f"Lowest price ({cfg['currency']})", scale=alt.Scale(zero=False)),
                color=alt.Color("route:N", title="Route"),
                tooltip=[alt.Tooltip("route:N"), alt.Tooltip("checked:T", format="%Y-%m-%d %H:%M"),
                         alt.Tooltip("price:Q", format=",.0f")])
            rule = alt.Chart(pd.DataFrame({"y": [cfg["max_price"]]})).mark_rule(
                strokeDash=[6, 4], color="#d62728").encode(y="y:Q")
            st.altair_chart((line + rule).properties(height=380), width="stretch")
            st.caption(f"Dashed red line = your price threshold ({cfg['currency']} {cfg['max_price']:,.0f}).")

            latest_run = hdf["run_id"].max()
            by_origin = (hdf[hdf["run_id"] == latest_run].groupby("origin", as_index=False)["price"].min()
                         .sort_values("price"))
            st.markdown("**Cheapest fare by origin (latest run)**")
            bar = alt.Chart(by_origin).mark_bar(cornerRadiusEnd=3).encode(
                x=alt.X("price:Q", title=f"Lowest price ({cfg['currency']})"),
                y=alt.Y("origin:N", sort="x", title=None),
                tooltip=["origin", alt.Tooltip("price:Q", format=",.0f")])
            st.altair_chart(bar.properties(height=max(120, 28 * len(by_origin))), width="stretch")

# =========================================================================== #
# Email & worker
# =========================================================================== #
with tab_mail:
    left, right = st.columns(2)
    with left:
        st.subheader("SMTP e-mail settings")
        s = notifier.get_smtp_settings()
        with st.form("smtp_form"):
            host = st.text_input("SMTP host", s["SMTP_HOST"])
            p1, p2 = st.columns(2)
            port = p1.text_input("Port", s["SMTP_PORT"])
            sec_opts = ["starttls", "ssl", "none"]
            security = p2.selectbox("Security", sec_opts,
                                    index=sec_opts.index(s["SMTP_SECURITY"]) if s["SMTP_SECURITY"] in sec_opts else 0)
            user = st.text_input("Username", s["SMTP_USER"])
            pwd = st.text_input("Password / App Password", type="password",
                                placeholder="(saved - leave blank to keep)" if s["SMTP_PASSWORD"] else "")
            sender = st.text_input("From address", s["ALERT_FROM"] or s["SMTP_USER"])
            to = st.text_input("Send alerts to (comma-separated)", s["ALERT_TO"])
            if st.form_submit_button("💾 Save e-mail settings", type="primary"):
                vals = {"SMTP_HOST": host, "SMTP_PORT": port, "SMTP_SECURITY": security, "SMTP_USER": user,
                        "ALERT_FROM": sender, "ALERT_TO": to}
                if pwd:
                    vals["SMTP_PASSWORD"] = pwd.replace(" ", "")
                notifier.save_smtp_settings(vals)
                st.success(f"Saved to {notifier.ENV_PATH}")
        if st.button("📧 Send Test Email"):
            try:
                notifier.send_test_email()
                st.success("Test e-mail sent - check your inbox (and spam folder).")
            except Exception as exc:  # noqa: BLE001
                st.error(f"Failed: {exc}")
        st.caption("Gmail: smtp.gmail.com · 587 · starttls · use a 16-character App Password (see README).")

        st.subheader("Alert de-duplication")
        st.write(f"{db.count_alerts()} fares already alerted (never e-mailed twice).")
        if st.button("Forget alerted fares"):
            db.clear_alerts()
            st.toast("Cleared - matching fares will be e-mailed again on the next run.")

    with right:
        st.subheader("Background worker")
        if ws["running"]:
            st.success(f"Running · heartbeat {ws['age']:.0f}s ago · interval {ws['heartbeat'].get('interval_hours')} h")
        else:
            st.error("Not running. Double-click start_worker.bat or register it in Task Scheduler (README).")
        if ws["last_error"]:
            st.caption(f"Last error ({ws['last_error'].get('time')}): {ws['last_error'].get('error')}")
        runs = db.get_runs(15)
        if runs:
            rdf = pd.DataFrame(runs)[["id", "started_at", "source", "status", "queries", "flights_found",
                                      "deals_found", "alerts_sent", "message"]]
            rdf["started_at"] = pd.to_datetime(rdf["started_at"], utc=True).dt.tz_convert(LOCAL_TZ).dt.strftime("%m-%d %H:%M")
            st.dataframe(rdf, hide_index=True, width="stretch")
        log_path = os.path.join(worker.LOG_DIR, "worker.log")
        if os.path.exists(log_path):
            with st.expander("Worker log (last 80 lines)"):
                with open(log_path, encoding="utf-8", errors="replace") as fh:
                    st.code("".join(fh.readlines()[-80:]) or "(empty)", language="log")

        with st.expander("🧹 Maintenance"):
            if st.button("Delete all price history"):
                db.clear_history()
                st.toast("Price history deleted.")
            if st.button("Reset all search parameters to defaults"):
                db.reset_config()
                st.rerun()
