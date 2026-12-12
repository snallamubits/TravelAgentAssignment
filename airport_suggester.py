"""
airport_suggester.py - Offline two-tier nearby-airport recommender (Canada + US).

Data source: `airportsdata` (MIT-licensed, bundled offline - no network needed).
Distances:   Haversine great-circle distance.

Tier 1 - Driving-distance airports
    Commercial airports whose estimated drive time from the home airport is
    <= `max_drive_hours` (default 4.5 h).
Tier 2 - Major international positioning hubs
    Large/medium hubs that are NOT in Tier 1 and lie within `tier2_max_km`
    (default 800 km) straight-line - reached by a short positioning flight or a
    long drive.

Each suggestion is ranked by total route distance
    Home -> Alternate hub (great-circle) + Alternate hub -> Destination (great-circle)
so the user sees which nearby airport gives the shortest overall journey.

Drive times
    Offline estimate: great-circle km x road factor / average speed (+ border wait).
    Optional refinement: `fetch_osrm_drive_times()` queries the free, open-source
    OSRM demo router (router.project-osrm.org) once for real road times; results
    are cached in SQLite by the caller. Note the haversine estimate cannot see
    lakes (e.g. Toronto -> Cleveland must drive around Lake Erie), so refining
    with OSRM gives much better tiering around the Great Lakes.
"""

from __future__ import annotations

import math
import time
from functools import lru_cache
from typing import Any

import requests

try:
    import airportsdata
except ImportError as exc:  # pragma: no cover
    raise SystemExit("airportsdata is required:  pip install airportsdata") from exc


EARTH_RADIUS_KM = 6371.0088
ROAD_FACTOR = 1.15          # road distance / straight-line distance (calibrated on Ontario-NY-QC routes)
AVG_SPEED_KMH = 100.0       # effective highway speed (paired with ROAD_FACTOR)
FLIGHT_SPEED_KMH = 780.0    # block-speed for short positioning hops
FLIGHT_OVERHEAD_H = 0.5     # taxi/climb/descent
OSRM_TIME_FACTOR = 0.82     # OSRM demo car profile is ~20% slower than real highway times
                            # (e.g. YYZ->BUF: OSRM 2h14 vs ~1h50 typical) - scale to realistic values

# Curated commercial-service airports in Canada & the US (scheduled passenger flights).
COMMERCIAL_AIRPORTS: set[str] = {
    # ---- Canada ----
    "YYZ", "YTZ", "YHM", "YKF", "YXU", "YQG", "YGK", "YOW", "YUL", "YQB", "YBG", "YVO",
    "YSB", "YAM", "YTS", "YQT", "YYB", "YWG", "YQR", "YXE", "YYC", "YEG", "YMM", "YVR",
    "YYJ", "YLW", "YXX", "YKA", "YXS", "YPR", "YHZ", "YQM", "YFC", "YSJ", "YYG", "YQX",
    "YYT", "YDF", "YQY", "YZF", "YXY", "YFB", "YQU", "YXJ", "YCG", "YXC", "YQL", "YQF",
    "YZR", "YQI", "YBL", "YWK", "YGP", "YYY",
    # ---- US Northeast ----
    "BOS", "PVD", "BDL", "MHT", "PWM", "BTV", "BGR", "PSM", "ALB", "SYR", "ROC", "BUF",
    "IAG", "ELM", "ITH", "BGM", "PBG", "OGS", "ART", "SWF", "HPN", "ISP", "LGA", "JFK",
    "EWR", "TTN", "ACY", "PHL", "ABE", "AVP", "MDT", "ERI", "PIT", "LBE", "SCE", "IPT",
    # ---- US Mid-Atlantic / South-East ----
    "BWI", "DCA", "IAD", "RIC", "ORF", "PHF", "ROA", "CHO", "LYH", "CRW", "CKB", "HTS",
    "RDU", "CLT", "GSO", "AVL", "ILM", "GSP", "CAE", "CHS", "MYR", "SAV", "ATL", "JAX",
    "MCO", "TPA", "MIA", "FLL", "PBI", "RSW", "SRQ", "PIE", "SFB", "TLH", "PNS", "BNA",
    "MEM", "TYS", "CHA", "TRI", "SDF", "LEX", "BHM", "HSV", "MSY",
    # ---- US Midwest ----
    "DTW", "FNT", "MBS", "LAN", "GRR", "AZO", "TVC", "PLN", "CIU", "MKG", "CLE", "CAK",
    "CMH", "DAY", "CVG", "TOL", "IND", "FWA", "SBN", "EVV", "ORD", "MDW", "RFD", "PIA",
    "BMI", "CMI", "SPI", "MLI", "MKE", "MSN", "GRB", "ATW", "CWA", "MSP", "DLH", "RST",
    "DSM", "CID", "DBQ", "STL", "MCI", "SGF", "OMA", "LNK", "FSD", "FAR", "BIS", "ICT",
    # ---- US South / West (major) ----
    "DFW", "DAL", "IAH", "HOU", "AUS", "SAT", "ELP", "OKC", "TUL", "LIT", "DEN", "SLC",
    "PHX", "TUS", "ABQ", "LAS", "LAX", "BUR", "LGB", "SNA", "ONT", "SAN", "SFO", "OAK",
    "SJC", "SMF", "PDX", "SEA", "GEG", "BOI", "ANC", "HNL", "OGG",
}

# Large & medium hubs - good long-haul positioning points (Tier 2 candidates).
POSITIONING_HUBS: set[str] = {
    "YYZ", "YUL", "YOW", "YVR", "YYC", "YEG", "YWG", "YHZ", "YQB",
    "BOS", "JFK", "EWR", "LGA", "PHL", "IAD", "DCA", "BWI", "ALB", "SYR", "BDL", "PIT",
    "CLE", "CMH", "CVG", "DTW", "IND", "ORD", "MDW", "MKE", "MSP", "STL", "MCI", "ATL",
    "CLT", "RDU", "BNA", "MCO", "MIA", "FLL", "TPA", "DFW", "IAH", "AUS", "DEN", "SLC",
    "PHX", "LAS", "LAX", "SFO", "SEA", "PDX", "SAN",
}

_EXCLUDE_NAME_WORDS = ("air force", "air reserve", "army", "naval", "heliport", "seaplane",
                       "air national guard", "military", "joint base", "marine corps")


# --------------------------------------------------------------------------- #
# Data access
# --------------------------------------------------------------------------- #
@lru_cache(maxsize=1)
def load_airports() -> dict[str, dict[str, Any]]:
    return airportsdata.load("IATA")


def get_airport(iata: str) -> dict[str, Any] | None:
    return load_airports().get((iata or "").strip().upper())


def resolve_airport(query: str) -> dict[str, Any] | None:
    """Accept an IATA code ('YYZ') or a city/airport name ('Toronto')."""
    q = (query or "").strip()
    if not q:
        return None
    ap = get_airport(q) if len(q) == 3 else None
    if ap:
        return ap
    ql = q.lower()
    matches = [a for a in load_airports().values()
               if ql in (a.get("city") or "").lower() or ql in (a.get("name") or "").lower()]
    if not matches:
        return None
    # Prefer commercial hubs, then "International" airports
    matches.sort(key=lambda a: (a["iata"] not in POSITIONING_HUBS,
                                a["iata"] not in COMMERCIAL_AIRPORTS,
                                "international" not in a["name"].lower()))
    return matches[0]


def airport_label(iata: str) -> str:
    ap = get_airport(iata)
    if not ap:
        return iata.upper()
    return f"{ap['iata']} - {ap['name']} ({ap.get('city') or ap.get('country')})"


def search_airports(text: str, limit: int = 15) -> list[dict[str, Any]]:
    tl = (text or "").strip().lower()
    if len(tl) < 2:
        return []
    out = []
    for a in load_airports().values():
        if tl == a["iata"].lower() or tl in (a.get("city") or "").lower() or tl in a["name"].lower():
            out.append(a)
    out.sort(key=lambda a: (a["iata"].lower() != tl, a["iata"] not in COMMERCIAL_AIRPORTS))
    return out[:limit]


# --------------------------------------------------------------------------- #
# Geometry
# --------------------------------------------------------------------------- #
def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def distance_between(a: str | dict, b: str | dict) -> float | None:
    a = get_airport(a) if isinstance(a, str) else a
    b = get_airport(b) if isinstance(b, str) else b
    if not a or not b:
        return None
    return haversine_km(a["lat"], a["lon"], b["lat"], b["lon"])


def estimate_drive(gc_km: float, cross_border: bool, border_wait_hours: float = 0.5) -> tuple[float, float]:
    """Offline heuristic -> (hours, road_km)."""
    road_km = gc_km * ROAD_FACTOR
    hours = road_km / AVG_SPEED_KMH + (border_wait_hours if cross_border else 0.0)
    return hours, road_km


def estimate_flight_hours(gc_km: float) -> float:
    return FLIGHT_OVERHEAD_H + gc_km / FLIGHT_SPEED_KMH


def fmt_hours(h: float | None) -> str:
    if h is None:
        return "-"
    total_min = int(round(h * 60))
    return f"{total_min // 60}h {total_min % 60:02d}m"


# --------------------------------------------------------------------------- #
# OSRM refinement (optional, online, open-source router)
# --------------------------------------------------------------------------- #
OSRM_URL = "https://router.project-osrm.org/table/v1/driving/"


def fetch_osrm_drive_times(home: str, iatas: list[str], chunk: int = 60,
                           timeout: int = 25) -> dict[str, tuple[float, float]]:
    """
    Real road drive times (hours, km) from `home` to each airport using the public
    OSRM demo server (1 request per <=60 airports, polite 1.2 s spacing).
    Raw OSRM values are returned (and cached); suggest_nearby() applies
    OSRM_TIME_FACTOR and border waits.
    """
    h = get_airport(home)
    if not h:
        return {}
    targets = [get_airport(i) for i in iatas]
    targets = [t for t in targets if t and t["iata"] != h["iata"]]
    out: dict[str, tuple[float, float]] = {}
    for start in range(0, len(targets), chunk):
        part = targets[start:start + chunk]
        coords = ";".join([f"{h['lon']:.5f},{h['lat']:.5f}"] + [f"{t['lon']:.5f},{t['lat']:.5f}" for t in part])
        url = f"{OSRM_URL}{coords}?sources=0&annotations=duration,distance"
        resp = requests.get(url, timeout=timeout,
                            headers={"User-Agent": "open-source-flight-deal-tracker/1.0"})
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != "Ok":
            raise RuntimeError(f"OSRM error: {data.get('code')} {data.get('message', '')}")
        durations = data["durations"][0]
        distances = data["distances"][0]
        for idx, t in enumerate(part, start=1):
            if durations[idx] is not None and distances[idx] is not None:
                out[t["iata"]] = (durations[idx] / 3600.0, distances[idx] / 1000.0)
        time.sleep(1.2)
    return out


# --------------------------------------------------------------------------- #
# Suggester
# --------------------------------------------------------------------------- #
def _is_candidate(ap: dict[str, Any], include_international_named: bool) -> bool:
    if ap.get("country") not in ("CA", "US") or not ap.get("iata"):
        return False
    name = (ap.get("name") or "").lower()
    if any(w in name for w in _EXCLUDE_NAME_WORDS):
        return False
    if ap["iata"] in COMMERCIAL_AIRPORTS:
        return True
    return include_international_named and "international" in name


def _route_metrics(home: dict, hub: dict, destinations: list[dict]) -> dict[str, Any]:
    leg1 = haversine_km(home["lat"], home["lon"], hub["lat"], hub["lon"])
    per_dest = {}
    for d in destinations:
        leg2 = haversine_km(hub["lat"], hub["lon"], d["lat"], d["lon"])
        direct = haversine_km(home["lat"], home["lon"], d["lat"], d["lon"])
        per_dest[d["iata"]] = {"total_km": leg1 + leg2, "detour_km": leg1 + leg2 - direct}
    best_dest = min(per_dest, key=lambda k: per_dest[k]["total_km"]) if per_dest else None
    return {"leg1_km": leg1, "per_dest": per_dest, "best_dest": best_dest,
            "best_total_km": per_dest[best_dest]["total_km"] if best_dest else leg1,
            "best_detour_km": per_dest[best_dest]["detour_km"] if best_dest else 0.0}


def suggest_nearby(home_iata: str,
                   destination_iatas: list[str],
                   max_drive_hours: float = 4.5,
                   tier2_max_km: float = 800.0,
                   border_wait_hours: float = 0.5,
                   drive_overrides: dict[str, tuple[float, float]] | None = None,
                   include_international_named: bool = False,
                   tier1_limit: int = 30,
                   tier2_limit: int = 30) -> dict[str, Any]:
    """
    Returns {"home": {...}, "tier1": [...], "tier2": [...], "destinations": [...]}
    Every suggestion dict contains display-ready fields.
    `drive_overrides` = {iata: (hours, km)} real road times (e.g. from OSRM cache).
    """
    home = resolve_airport(home_iata)
    if not home:
        raise ValueError(f"Unknown home airport: {home_iata!r}")
    dests = [d for d in (get_airport(x) for x in destination_iatas) if d]
    drive_overrides = drive_overrides or {}

    tier1, tier2 = [], []
    for ap in load_airports().values():
        if ap["iata"] == home["iata"] or not _is_candidate(ap, include_international_named):
            continue
        gc_km = haversine_km(home["lat"], home["lon"], ap["lat"], ap["lon"])
        if gc_km > max(tier2_max_km, 1200):
            continue
        cross_border = ap["country"] != home["country"]
        if ap["iata"] in drive_overrides:
            raw_h, road_km = drive_overrides[ap["iata"]]
            drive_h = raw_h * OSRM_TIME_FACTOR + (border_wait_hours if cross_border else 0.0)
            drive_src = "OSRM road"
        else:
            drive_h, road_km = estimate_drive(gc_km, cross_border, border_wait_hours)
            drive_src = "estimate"

        route = _route_metrics(home, ap, dests)
        item = {
            "iata": ap["iata"],
            "name": ap["name"],
            "city": ap.get("city") or "",
            "region": ap.get("subd") or "",
            "country": ap["country"],
            "lat": ap["lat"],
            "lon": ap["lon"],
            "gc_km": round(gc_km),
            "road_km": round(road_km),
            "drive_hours": round(drive_h, 2),
            "drive_source": drive_src,
            "cross_border": cross_border,
            "is_hub": ap["iata"] in POSITIONING_HUBS,
            "best_dest": route["best_dest"],
            "total_route_km": round(route["best_total_km"]),
            "detour_km": round(route["best_detour_km"]),
            "per_dest_km": {k: round(v["total_km"]) for k, v in route["per_dest"].items()},
        }

        if drive_h <= max_drive_hours:
            item["tier"] = 1
            item["positioning"] = f"Drive ~{fmt_hours(drive_h)}" + (" (incl. border)" if cross_border else "")
            item["positioning_hours"] = round(drive_h, 2)
            tier1.append(item)
        elif ap["iata"] in POSITIONING_HUBS and gc_km <= tier2_max_km:
            fh = estimate_flight_hours(gc_km)
            item["tier"] = 2
            item["positioning"] = f"Fly ~{fmt_hours(fh)} / drive ~{fmt_hours(drive_h)}"
            item["positioning_hours"] = round(min(fh + 2.0, drive_h), 2)  # +2 h airport overhead
            tier2.append(item)

    tier1.sort(key=lambda x: (x["total_route_km"], x["drive_hours"]))
    tier2.sort(key=lambda x: (x["total_route_km"], x["gc_km"]))

    direct = {d["iata"]: round(haversine_km(home["lat"], home["lon"], d["lat"], d["lon"])) for d in dests}
    return {
        "home": {"iata": home["iata"], "name": home["name"], "city": home.get("city"),
                 "country": home["country"], "lat": home["lat"], "lon": home["lon"],
                 "direct_km": direct},
        "destinations": [{"iata": d["iata"], "name": d["name"], "city": d.get("city")} for d in dests],
        "tier1": tier1[:tier1_limit],
        "tier2": tier2[:tier2_limit],
    }


def osrm_candidates(home_iata: str, tier2_max_km: float = 800.0,
                    include_international_named: bool = True) -> list[str]:
    """Airports worth refining with OSRM (everything that could be Tier 1 or Tier 2)."""
    home = resolve_airport(home_iata)
    if not home:
        return []
    out = []
    for ap in load_airports().values():
        if ap["iata"] == home["iata"] or not _is_candidate(ap, include_international_named):
            continue
        gc = haversine_km(home["lat"], home["lon"], ap["lat"], ap["lon"])
        if gc <= 550 or (ap["iata"] in POSITIONING_HUBS and gc <= tier2_max_km):
            out.append(ap["iata"])
    return out


if __name__ == "__main__":
    res = suggest_nearby("YYZ", ["MAA", "BLR"])
    print(f"Home: {res['home']['iata']} {res['home']['name']}  direct: {res['home']['direct_km']}")
    for tier in ("tier1", "tier2"):
        print(f"\n== {tier.upper()} ==")
        for s in res[tier]:
            print(f"{s['iata']:4} {s['city'][:18]:18} {s['country']} gc={s['gc_km']:>4} km  "
                  f"{s['positioning']:<38} total->{s['best_dest']}={s['total_route_km']} km "
                  f"(+{s['detour_km']} km)")
