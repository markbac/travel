"""Live bus positions from the Department for Transport's Bus Open Data Service (BODS).

Needs a free API key from https://data.bus-data.dft.gov.uk/ . Buses report their position about every
30 seconds in SIRI-VM (XML). We pick out one route's buses and say how far each is from your stop.
"""

from __future__ import annotations

import math
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

API = "https://data.bus-data.dft.gov.uk/api/v1/datafeed/"
NS = {"s": "http://www.siri.org.uk/siri"}
STALE_SECONDS = 180  # a bus that hasn't reported for this long is ignored


def distance_km(a_lat: float, a_lon: float, b_lat: float, b_lon: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp, dl = p2 - p1, math.radians(b_lon - a_lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def _text(el: Optional[ET.Element], path: str) -> str:
    found = el.find(path, NS) if el is not None else None
    return (found.text or "").strip() if found is not None and found.text else ""


def _time(value: str) -> Optional[datetime]:
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def parse_vehicles(xml_text: str, line: str, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    now = now or datetime.now(timezone.utc)
    if "<!DOCTYPE" in xml_text[:2000].upper() or "<!ENTITY" in xml_text.upper():
        raise ValueError("Unexpected bus data")  # SIRI-VM never needs these; refuse entity tricks
    root = ET.fromstring(xml_text)
    out = []
    for va in root.iter(f"{{{NS['s']}}}VehicleActivity"):
        j = va.find("s:MonitoredVehicleJourney", NS)
        name = _text(j, "s:PublishedLineName") or _text(j, "s:LineRef")
        if name.lower() != line.lower():
            continue
        try:
            lat = float(_text(j, "s:VehicleLocation/s:Latitude"))
            lon = float(_text(j, "s:VehicleLocation/s:Longitude"))
        except ValueError:
            continue
        seen = _time(_text(va, "s:RecordedAtTime"))
        age = (now - seen).total_seconds() if seen else None
        if age is None or age > STALE_SECONDS:
            continue
        bearing = _text(j, "s:Bearing")
        out.append(
            {
                "line": name,
                "vehicle": _text(j, "s:VehicleRef"),
                "lat": lat,
                "lon": lon,
                "bearing": float(bearing) if bearing.replace(".", "", 1).isdigit() else None,
                "from": _text(j, "s:OriginName").replace("_", " "),
                "to": _text(j, "s:DestinationName").replace("_", " "),
                "departed": _text(j, "s:OriginAimedDepartureTime"),
                "direction": _text(j, "s:DirectionRef"),
                "ageSeconds": int(max(0, age)),
            }
        )
    return out


ROUTE_KEYS = ("line", "operator", "stopName", "stopLat", "stopLon", "weekdaysOnly", "windows", "dashboardTo")


def routes_of(bc: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The routes to follow: bus.routes, or the single route of older settings."""
    routes = bc.get("routes")
    if not isinstance(routes, list) or (not routes and (bc.get("line") or "").strip()):
        routes = [{k: bc.get(k) for k in ROUTE_KEYS}] if (bc.get("line") or "").strip() else []
    return [r for r in routes if isinstance(r, dict) and (r.get("line") or "").strip()]


def in_window(bc: Dict[str, Any], now_local: datetime) -> bool:
    """Weekdays only (if chosen), and within one of the HH:MM-HH:MM windows; no windows means all day."""
    if bc.get("weekdaysOnly") is not False and now_local.weekday() >= 5:
        return False
    if not [w for w in bc.get("windows") or [] if (w or "").strip()]:
        return True
    t = now_local.hour * 60 + now_local.minute
    for win in bc.get("windows") or []:
        try:
            a, b = (win or "").split("-")
            ah, am = map(int, a.split(":"))
            bh, bm = map(int, b.split(":"))
        except ValueError:
            continue
        if ah * 60 + am <= t <= bh * 60 + bm:
            return True
    return False


def fetch(bc: Dict[str, Any], stop: tuple) -> Dict[str, Any]:
    q = {"api_key": (bc.get("apiKey") or "").strip(), "lineRef": bc.get("line", "")}
    if (bc.get("operator") or "").strip():
        q["operatorRef"] = bc["operator"].strip()
    req = urllib.request.Request(f"{API}?{urlencode(q)}", headers={"User-Agent": "travel-home-display/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        xml_text = r.read(20 * 1024 * 1024).decode("utf-8", "replace")
    buses = parse_vehicles(xml_text, bc.get("line", ""))
    for b in buses:
        b["km"] = round(distance_km(stop[0], stop[1], b["lat"], b["lon"]), 1)
    buses.sort(key=lambda b: b["km"])
    return {"configured": True, "line": bc.get("line", ""), "stopName": bc.get("stopName") or "your stop", "buses": buses}


# ---------------------------------------------------------------------------
# Route shapes (the roads each route follows, and its stops) from bustimes.org
# ---------------------------------------------------------------------------

BUSTIMES = "https://bustimes.org"


def _bustimes_json(path: str) -> Any:
    import json

    req = urllib.request.Request(f"{BUSTIMES}{path}", headers={"User-Agent": "travel-home-display/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read(8 * 1024 * 1024).decode("utf-8"))


def route_shape(line: str, operator: str = "", near: Optional[tuple] = None) -> Dict[str, Any]:
    """The route's path as lines of [lon, lat], and its stops, for drawing on the map."""
    if not operator:
        raise LookupError("Add the bus company code to draw the route")
    # bustimes.org filters by company but not by route number, so pick the route out ourselves.
    found: List[Dict[str, Any]] = []
    url: Optional[str] = f"/api/services/?{urlencode({'operator': operator, 'limit': 200})}"
    for _ in range(5):
        page = _bustimes_json(url)
        found += [svc for svc in page.get("results") or [] if str(svc.get("line_name", "")).lower() == line.lower()]
        nxt = page.get("next") or ""
        url = nxt[len(BUSTIMES):] if nxt.startswith(BUSTIMES) else None
        if not url:
            break
    best: Optional[Dict[str, Any]] = None
    best_km = None
    for svc in found[:6]:
        sid = svc.get("id")
        if not isinstance(sid, int):
            continue
        data = _bustimes_json(f"/services/{sid}.json")
        stops = [f["geometry"]["coordinates"] for f in (data.get("stops") or {}).get("features", []) if f.get("geometry")]
        km = min((distance_km(near[0], near[1], s[1], s[0]) for s in stops), default=None) if near else 0
        if best is None or (km is not None and (best_km is None or km < best_km)):
            lines = [seg for seg in ((data.get("geometry") or {}).get("coordinates") or []) if len(seg) > 1]
            best, best_km = {"line": line, "name": svc.get("description", ""), "serviceId": sid, "lines": lines, "stops": stops}, km
        if not near:
            break
    if best is None:
        raise LookupError(f"No route {line} found on bustimes.org")
    return best


def bearing_to(a_lat: float, a_lon: float, b_lat: float, b_lon: float) -> float:
    """Compass bearing (degrees) from a to b."""
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dl = math.radians(b_lon - a_lon)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


_last_km: Dict[str, float] = {}


def heading_for_stop(b: Dict[str, Any], stop: tuple) -> Optional[bool]:
    """True if the bus is coming towards the stop, False if going away, None if we can't tell.

    Uses how its distance changed since we last saw it; failing that, which way it's pointing.
    """
    key = f"{b.get('line')}:{b.get('vehicle')}:{stop}"
    before = _last_km.get(key)
    _last_km[key] = b["km"]
    if b["km"] < 0.15:
        return True  # at the stop
    if before is not None and abs(before - b["km"]) >= 0.05:
        return b["km"] < before
    if b.get("bearing") is None:
        return None
    diff = abs((bearing_to(b["lat"], b["lon"], stop[0], stop[1]) - b["bearing"] + 180) % 360 - 180)
    return diff < 90


# ---------------------------------------------------------------------------
# Timetabled and expected times at your stop (bustimes.org: live trips and delays)
# ---------------------------------------------------------------------------

_trips: Dict[int, Dict[str, Any]] = {}  # trip id -> trip (timetable), kept for the day


def _trip(trip_id: int) -> Dict[str, Any]:
    if len(_trips) > 400:
        _trips.clear()
    if trip_id not in _trips:
        _trips[trip_id] = _bustimes_json(f"/api/trips/{trip_id}/")
    return _trips[trip_id]


def _reg(text: Any) -> str:
    """'1105 - YX25 NWV' or 'YX25NWV' -> 'YX25NWV'."""
    return str(text or "").split(" - ")[-1].replace(" ", "").upper()


def _hhmm_plus(hhmm: str, seconds: float) -> str:
    h, m = (int(x) for x in hhmm.split(":")[:2])
    total = (h * 60 + m + round(seconds / 60)) % (24 * 60)
    return f"{total // 60:02d}:{total % 60:02d}"


def stop_times(service_id: int, stop: tuple, near_km: float = 0.25) -> List[Dict[str, Any]]:
    """For each live bus on the service: its timetabled and expected time at the stop, or that it's passed.

    Returns [{reg, lat, lon, scheduled "HH:MM", expected "HH:MM", lateMinutes, passed}].
    """
    out: List[Dict[str, Any]] = []
    for v in _bustimes_json(f"/vehicles.json?service={int(service_id)}") or []:
        trip_id = v.get("trip_id")
        coords = v.get("coordinates") or [None, None]
        row: Dict[str, Any] = {"reg": _reg((v.get("vehicle") or {}).get("name")), "lon": coords[0], "lat": coords[1]}
        if not isinstance(trip_id, int):
            continue
        try:
            times = _trip(trip_id).get("times") or []
        except Exception:  # noqa: BLE001 - no timetable for this trip; skip it
            continue
        nxt = ((v.get("progress") or {}).get("next_stop")) or ""
        start = next((i for i, t in enumerate(times) if (t.get("stop") or {}).get("atco_code") == nxt), 0)
        mine = None
        for t in times[start:]:
            loc = (t.get("stop") or {}).get("location") or []
            if len(loc) == 2 and distance_km(stop[0], stop[1], loc[1], loc[0]) <= near_km:
                mine = t
                break
        if mine is None:
            out.append({**row, "passed": True})
            continue
        aimed = mine.get("aimed_arrival_time") or mine.get("aimed_departure_time")
        if not aimed:
            continue
        delay = float(v.get("delay") or 0)
        out.append({**row, "passed": False, "scheduled": aimed[:5], "expected": _hhmm_plus(aimed, delay), "lateMinutes": round(delay / 60)})
    return out


def match_times(buses: List[Dict[str, Any]], times: List[Dict[str, Any]]) -> None:
    """Copy each bus's times onto it, matched by registration or failing that by position."""
    for b in buses:
        hit = next((t for t in times if t["reg"] and t["reg"] == _reg(b.get("vehicle"))), None)
        if hit is None:
            close = [(distance_km(b["lat"], b["lon"], t["lat"], t["lon"]), t) for t in times if t.get("lat") is not None]
            close.sort(key=lambda x: x[0])
            hit = close[0][1] if close and close[0][0] < 0.4 else None
        if hit is None:
            continue
        if hit["passed"]:
            b["coming"] = False
        else:
            b.update(coming=True, scheduled=hit["scheduled"], expected=hit["expected"], lateMinutes=hit["lateMinutes"])
