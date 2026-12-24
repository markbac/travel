"""Local traffic from TomTom: journey times with live delays, incidents near home, map tiles.

The API key stays on the server: displays ask this service, which asks TomTom.
Free TomTom developer keys allow 2,500 routing/search/incident requests and 50,000 tiles a day;
results are cached (journeys and incidents for 5 minutes) to stay far below that.
"""

from __future__ import annotations

import concurrent.futures
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

API = "https://api.tomtom.com"
TIMEOUT = 10
JOURNEY_SECONDS = 300
TILE_SECONDS = {"base": 7 * 86400, "flow": 300, "incidents": 300}
TILE_PATHS = {
    "base": "/map/1/tile/basic/night/{z}/{x}/{y}.png",
    "flow": "/traffic/map/4/tile/flow/relative0-dark/{z}/{x}/{y}.png",
    "incidents": "/traffic/map/4/tile/incidents/night/{z}/{x}/{y}.png",
}
INCIDENT_KINDS = {
    1: "Accident", 2: "Fog", 3: "Dangerous conditions", 4: "Rain", 5: "Ice", 6: "Queueing traffic",
    7: "Lane closed", 8: "Road closed", 9: "Roadworks", 10: "Wind", 11: "Flooding", 14: "Broken-down vehicle",
}
MAGNITUDE = {0: "unknown", 1: "minor", 2: "moderate", 3: "major", 4: "closed"}

_lock = threading.Lock()
_cache: Dict[str, Tuple[float, Any]] = {}
_tiles: Dict[str, Tuple[float, bytes]] = {}
MAX_TILES = 600


class TrafficError(Exception):
    pass


def _cached(key: str, max_age: float) -> Optional[Any]:
    with _lock:
        hit = _cache.get(key)
    return hit[1] if hit and time.time() - hit[0] < max_age else None


def _store(key: str, value: Any) -> Any:
    with _lock:
        _cache[key] = (time.time(), value)
    return value


def clear_cache() -> None:
    with _lock:
        _cache.clear()
        _tiles.clear()


def _get(path: str, key: str, params: Optional[Dict[str, Any]] = None, raw: bool = False) -> Any:
    query = urllib.parse.urlencode({**(params or {}), "key": key})
    req = urllib.request.Request(f"{API}{path}?{query}", headers={"User-Agent": "travel-home-display/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        # Messages never include the URL: it carries the key.
        if exc.code in (401, 403):
            raise TrafficError("TomTom didn't accept the API key") from None
        if exc.code == 429:
            raise TrafficError("TomTom's daily limit for this key is used up") from None
        if exc.code == 400:
            raise TrafficError("TomTom couldn't use one of the places (check the addresses)") from None
        raise TrafficError(f"TomTom answered {exc.code}") from None
    except (urllib.error.URLError, OSError):
        raise TrafficError("Couldn't reach TomTom") from None
    if raw:
        return body
    try:
        return json.loads(body)
    except ValueError:
        raise TrafficError("TomTom sent something unexpected") from None


# ---- Places

_LATLON = re.compile(r"^\s*(-?\d{1,2}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*$")


def geocode(key: str, address: str, country: str = "") -> Dict[str, Any]:
    """Address (or "lat, lon") -> {lat, lon, label}. Remembered for a week."""
    address = (address or "").strip()
    if not address:
        raise TrafficError("An address is missing")
    m = _LATLON.match(address)
    if m:
        return {"lat": float(m.group(1)), "lon": float(m.group(2)), "label": address}
    ck = f"geo:{country}:{address.lower()}"
    hit = _cached(ck, 7 * 86400)
    if hit:
        return hit
    params = {"limit": 1}
    if country:
        params["countrySet"] = country
    data = _get(f"/search/2/geocode/{urllib.parse.quote(address)}.json", key, params)
    results = data.get("results") or []
    if not results:
        raise TrafficError(f"Couldn't find \"{address}\"")
    pos = results[0].get("position") or {}
    label = ((results[0].get("address") or {}).get("freeformAddress")) or address
    return _store(ck, {"lat": float(pos["lat"]), "lon": float(pos["lon"]), "label": label})


# ---- Journeys

def _thin(points: List[Dict[str, float]], keep: int = 600) -> List[List[float]]:
    pts = [[round(p["latitude"], 5), round(p["longitude"], 5)] for p in points if "latitude" in p]
    if len(pts) <= keep:
        return pts
    step = (len(pts) - 1) / (keep - 1)
    return [pts[round(i * step)] for i in range(keep)]


def route(key: str, a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
    path = f"/routing/1/calculateRoute/{a['lat']},{a['lon']}:{b['lat']},{b['lon']}/json"
    data = _get(path, key, {
        "traffic": "true", "travelMode": "car", "routeType": "fastest",
        "computeTravelTimeFor": "all", "departAt": "now",
    })
    routes = data.get("routes") or []
    if not routes:
        raise TrafficError("TomTom found no route")
    s = routes[0].get("summary") or {}
    points: List[Dict[str, float]] = []
    for leg in routes[0].get("legs") or []:
        points.extend(leg.get("points") or [])
    travel = int(s.get("travelTimeInSeconds") or 0)
    usual = int(s.get("historicTrafficTravelTimeInSeconds") or s.get("noTrafficTravelTimeInSeconds") or travel)
    free_flow = int(s.get("noTrafficTravelTimeInSeconds") or usual)
    delay = int(s.get("trafficDelayInSeconds") or 0)
    return {
        "seconds": travel,
        "usualSeconds": usual,
        "freeFlowSeconds": free_flow,
        "delaySeconds": delay,
        "metres": int(s.get("lengthInMeters") or 0),
        "arrival": s.get("arrivalTime") or "",
        "points": _thin(points),
    }


def status_for(seconds: int, free_flow: int, delay: int) -> str:
    base = max(free_flow, 60)
    extra = max(delay, seconds - free_flow, 0)
    if extra < 120 or extra / base < 0.10:
        return "clear"
    if extra / base < 0.30:
        return "slow"
    return "heavy"


def _after(clock: str, now: datetime) -> bool:
    m = re.match(r"^(\d{1,2}):(\d{2})$", (clock or "").strip())
    if not m:
        return False
    return (now.hour, now.minute) >= (int(m.group(1)), int(m.group(2)))


# ---- Incidents

_INCIDENT_FIELDS = (
    "{incidents{type,geometry{type,coordinates},properties{iconCategory,magnitudeOfDelay,"
    "events{description,code},startTime,endTime,from,to,length,delay,roadNumbers}}}"
)


def _box(lat: float, lon: float, km: float) -> str:
    dlat = km / 111.0
    dlon = km / (111.0 * max(math.cos(math.radians(lat)), 0.2))
    return f"{lon - dlon:.5f},{lat - dlat:.5f},{lon + dlon:.5f},{lat + dlat:.5f}"


def _to_segment(p: List[float], a: List[float], b: List[float]) -> float:
    """Metres from p to the segment a-b (flat approximation, fine at these distances)."""
    k = 111_320.0
    c = math.cos(math.radians(p[0]))
    ax, ay = (a[1] - p[1]) * k * c, (a[0] - p[0]) * k
    bx, by = (b[1] - p[1]) * k * c, (b[0] - p[0]) * k
    dx, dy = bx - ax, by - ay
    t = 0.0 if dx == dy == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / (dx * dx + dy * dy)))
    return math.hypot(ax + t * dx, ay + t * dy)


def near_route(p: List[float], routes: List[List[List[float]]], metres: float = 60) -> bool:
    return any(_to_segment(p, r[i], r[i + 1]) <= metres for r in routes for i in range(len(r) - 1))


def _metres(a: List[float], b: List[float]) -> float:
    k = 111_320.0
    return math.hypot((a[0] - b[0]) * k, (a[1] - b[1]) * k * math.cos(math.radians(a[0])))


def _search_box(home: Dict[str, Any], km: float, routes: List[List[List[float]]]) -> str:
    """Box around home (radius km) grown to take in every route, within TomTom's 10,000 km² limit."""
    w, s_, e, n = (float(v) for v in _box(home["lat"], home["lon"], km).split(","))
    pts = [p for r in routes for p in r]
    if pts:
        pad_lat, pad_lon = 0.02, 0.03
        s2 = min(s_, min(p[0] for p in pts) - pad_lat)
        n2 = max(n, max(p[0] for p in pts) + pad_lat)
        w2 = min(w, min(p[1] for p in pts) - pad_lon)
        e2 = max(e, max(p[1] for p in pts) + pad_lon)
        area = (n2 - s2) * 111 * (e2 - w2) * 111 * max(math.cos(math.radians((n2 + s2) / 2)), 0.2)
        if area <= 9500:
            w, s_, e, n = w2, s2, e2, n2
    return f"{w:.5f},{s_:.5f},{e:.5f},{n:.5f}"


def incidents(key: str, home: Dict[str, Any], km: float, routes: List[List[List[float]]],
              names: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Incidents on any route, plus those within km of home. names[i] is the journey routes[i] belongs to."""
    names = names or [""] * len(routes)
    km = min(max(km, 2.0), 45.0)
    data = _get("/traffic/services/5/incidentDetails", key, {
        "bbox": _search_box(home, km, routes), "fields": _INCIDENT_FIELDS,
        "language": "en-GB", "timeValidityFilter": "present",
    })
    out = []
    for inc in data.get("incidents") or []:
        p = inc.get("properties") or {}
        geom = inc.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if geom.get("type") == "Point":
            coords = [coords]
        pts = [[c[1], c[0]] for c in coords if isinstance(c, list) and len(c) >= 2]
        if not pts:
            continue
        events = p.get("events") or []
        kind = INCIDENT_KINDS.get(p.get("iconCategory"), "Incident")
        sample = pts[:: max(1, len(pts) // 8)]
        on = [names[i] for i, r in enumerate(routes) if any(near_route(a, [r]) for a in sample)]
        on_route = bool(on)
        near_home = min(_metres(a, [home["lat"], home["lon"]]) for a in pts) <= km * 1000
        if not (on_route or near_home):
            continue  # inside the search box only because a route passes nearby
        out.append({
            "kind": kind,
            "description": "; ".join(e.get("description", "") for e in events if e.get("description")) or kind,
            "roads": ", ".join(p.get("roadNumbers") or []),
            "from": p.get("from") or "",
            "to": p.get("to") or "",
            "delayMinutes": round((p.get("delay") or 0) / 60),
            "magnitude": MAGNITUDE.get(p.get("magnitudeOfDelay"), "unknown"),
            "severity": int(p.get("magnitudeOfDelay") or 0),
            "onRoute": on_route,
            "routes": [n for n in on if n],
            "lat": pts[len(pts) // 2][0],
            "lon": pts[len(pts) // 2][1],
            "endTime": p.get("endTime") or "",
        })
    out.sort(key=lambda i: (not i["onRoute"], -i["severity"], -i["delayMinutes"]))
    return out[:15]


# ---- Everything the Traffic screen needs

def traffic_settings(cfg: Dict[str, Any]) -> Dict[str, Any]:
    t = cfg.get("traffic") or {}
    return t if isinstance(t, dict) else {}


def is_configured(cfg: Dict[str, Any]) -> bool:
    t = traffic_settings(cfg)
    dests = [d for d in t.get("destinations") or [] if isinstance(d, dict) and d.get("enabled", True) and (d.get("address") or "").strip()]
    return bool((t.get("apiKey") or "").strip() and ((t.get("home") or {}).get("address") or "").strip() and dests)


def get_traffic(cfg: Dict[str, Any], now: Optional[datetime] = None, force: bool = False,
                direction: str = "auto") -> Dict[str, Any]:
    """direction: "auto" (towards home after returnAfter), "to" (from home) or "home"."""
    t = traffic_settings(cfg)
    if not is_configured(cfg):
        return {"configured": False}
    now = now or datetime.now().astimezone()
    key = t["apiKey"].strip()
    country = (t.get("country") or "").strip().upper()[:2]
    auto_returning = _after(t.get("returnAfter") or "", now)
    returning = {"to": False, "home": True}.get(direction, auto_returning)
    signature = json.dumps([t.get("home"), t.get("destinations"), country, returning, t.get("incidentRadiusKm")], sort_keys=True)
    ck = f"traffic:{hash(key)}:{signature}"
    if not force:
        hit = _cached(ck, JOURNEY_SECONDS)
        if hit:
            return hit

    result: Dict[str, Any] = {"configured": True, "returning": returning, "autoReturning": auto_returning,
                              "direction": direction if direction in ("to", "home") else "auto",
                              "journeys": [], "incidents": [],
                              "updated": now.isoformat(timespec="seconds"), "errors": []}
    try:
        home_name = ((t.get("home") or {}).get("name") or "Home").strip() or "Home"
        home = {**geocode(key, t["home"]["address"], country), "name": home_name}
    except TrafficError as exc:
        return {"configured": True, "error": f"Home: {exc}", "journeys": [], "incidents": []}
    result["home"] = {"lat": home["lat"], "lon": home["lon"], "name": home_name}

    dests = [d for d in t.get("destinations") or [] if isinstance(d, dict) and d.get("enabled", True) and (d.get("address") or "").strip()]

    def one(d: Dict[str, Any]) -> Dict[str, Any]:
        name = (d.get("name") or "Work").strip() or "Work"
        try:
            place = geocode(key, d["address"], country)
            a, b = (place, home) if returning else (home, place)
            r = route(key, a, b)
        except TrafficError as exc:
            return {"id": d.get("id"), "name": name, "error": str(exc)}
        return {
            "id": d.get("id"), "name": name,
            "title": f"{name} → {home_name}" if returning else f"{home_name} → {name}",
            "place": {"lat": place["lat"], "lon": place["lon"]},
            "minutes": round(r["seconds"] / 60),
            "usualMinutes": round(r["usualSeconds"] / 60),
            "freeFlowMinutes": round(r["freeFlowSeconds"] / 60),
            "delayMinutes": round(r["delaySeconds"] / 60),
            "km": round(r["metres"] / 1000, 1),
            "arrival": r["arrival"],
            "status": status_for(r["seconds"], r["freeFlowSeconds"], r["delaySeconds"]),
            "points": r["points"],
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        result["journeys"] = list(pool.map(one, dests[:6]))

    try:
        km = float(t.get("incidentRadiusKm") or 15)
    except (TypeError, ValueError):
        km = 15.0
    try:
        routed = [j for j in result["journeys"] if j.get("points")]
        result["incidents"] = incidents(key, home, km, [j["points"] for j in routed], [j["name"] for j in routed])
    except TrafficError as exc:
        result["errors"].append(f"Incidents: {exc}")
    return _store(ck, result)


def tile(cfg: Dict[str, Any], kind: str, z: int, x: int, y: int) -> bytes:
    key = (traffic_settings(cfg).get("apiKey") or "").strip()
    if kind not in TILE_PATHS or not key:
        raise TrafficError("No such map layer")
    if not (0 <= z <= 18 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        raise TrafficError("Tile out of range")
    ck = f"{kind}/{z}/{x}/{y}"
    with _lock:
        hit = _tiles.get(ck)
    if hit and time.time() - hit[0] < TILE_SECONDS[kind]:
        return hit[1]
    data = _get(TILE_PATHS[kind].format(z=z, x=x, y=y), key, {"tileSize": 256}, raw=True)
    with _lock:
        if len(_tiles) >= MAX_TILES:
            for old in sorted(_tiles, key=lambda k: _tiles[k][0])[: MAX_TILES // 4]:
                _tiles.pop(old, None)
        _tiles[ck] = (time.time(), data)
    return data


def demo_traffic(now: Optional[datetime] = None, direction: str = "auto") -> Dict[str, Any]:
    """Made-up journeys so the screen can be seen before a key is added."""
    now = now or datetime.now().astimezone()

    def arrive(mins: int) -> str:
        return (now + timedelta(minutes=mins)).isoformat(timespec="seconds")

    return {
        "configured": True, "demo": True, "returning": direction == "home", "autoReturning": False,
        "direction": direction if direction in ("to", "home") else "auto", "updated": now.isoformat(timespec="seconds"),
        "home": None, "errors": [],
        "journeys": [
            {"id": "d1", "name": "Work", "title": "Work → Home" if direction == "home" else "Home → Work", "minutes": 34, "usualMinutes": 27,
             "freeFlowMinutes": 24, "delayMinutes": 9, "km": 23.4, "arrival": arrive(34), "status": "slow", "points": []},
            {"id": "d2", "name": "School", "title": "School → Home" if direction == "home" else "Home → School", "minutes": 9, "usualMinutes": 9,
             "freeFlowMinutes": 8, "delayMinutes": 0, "km": 3.1, "arrival": arrive(9), "status": "clear", "points": []},
        ],
        "incidents": [
            {"kind": "Roadworks", "description": "Lane closed", "roads": "A1", "from": "Example Roundabout",
             "to": "Sample Lane", "delayMinutes": 6, "magnitude": "moderate", "severity": 2, "onRoute": True, "routes": ["Work"]},
            {"kind": "Queueing traffic", "description": "Slow traffic", "roads": "M1", "from": "J7",
             "to": "J8", "delayMinutes": 3, "magnitude": "minor", "severity": 1, "onRoute": False, "routes": []},
        ],
    }
