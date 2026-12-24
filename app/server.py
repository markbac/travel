"""Travel: journey times and live buses for the displays on the home network, and one place to set them up."""

from __future__ import annotations

import copy
import gzip
import ipaddress
import json
import logging
import os
import re
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import bus
import traffic

log = logging.getLogger("server")
WEB = Path(__file__).parent / "web"
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".svg": "image/svg+xml"}
STATIC = {"/" + p.name: p for p in WEB.iterdir() if p.suffix in TYPES}
STATIC["/"] = WEB / "index.html"
HOME_NETWORKS = "10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 127.0.0.0/8 100.64.0.0/10 ::1/128 fc00::/7 fe80::/10"
SAVED = "__saved__"
DEFAULTS = {
    "home": {"lat": None, "lon": None},
    "traffic": {"apiKey": "", "home": {"name": "Home", "address": ""}, "destinations": [], "returnAfter": "12:00",
                "incidentRadiusKm": 15, "country": "GB"},
    "bus": {"apiKey": "", "routes": []},
}


# ---- settings

def number(v, low, high):
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if low <= n <= high else None


def text(v, most=120) -> str:
    return str(v if v is not None else "").strip()[:most]


def clean(new: dict, old: dict) -> dict:
    """Only the settings we know, tidied. A key sent back as the placeholder keeps its saved value."""
    def key(section):
        v = text((new.get(section) or {}).get("apiKey"), 200)
        return old[section]["apiKey"] if v == SAVED else v

    home, t, b = new.get("home") or {}, new.get("traffic") or {}, new.get("bus") or {}
    after = text(t.get("returnAfter"), 5)
    if after and not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", after):
        raise ValueError("The time to switch to journeys home should look like 12:00")
    routes = []
    for r in b.get("routes") or []:
        if not text(r.get("line")):
            continue
        windows = [w.replace(" ", "") for w in map(text, r.get("windows") or []) if w]
        for w in windows:
            if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d-([01]?\d|2[0-3]):[0-5]\d", w):
                raise ValueError(f"Route {text(r['line'], 8)}: times should look like 07:00-09:00")
        routes.append({"line": text(r["line"], 8), "operator": text(r.get("operator"), 8).upper(), "stopName": text(r.get("stopName")),
                       "stopLat": number(r.get("stopLat"), -90, 90), "stopLon": number(r.get("stopLon"), -180, 180),
                       "weekdaysOnly": r.get("weekdaysOnly") is not False, "windows": windows, "dashboardTo": text(r.get("dashboardTo"))})
    return {
        "home": {"lat": number(home.get("lat"), -90, 90), "lon": number(home.get("lon"), -180, 180)},
        "traffic": {
            "apiKey": key("traffic"),
            "home": {"name": text((t.get("home") or {}).get("name"), 40) or "Home", "address": text((t.get("home") or {}).get("address"))},
            "destinations": [{"id": text(d.get("id"), 40) or f"d{i}", "name": text(d.get("name"), 40), "address": text(d.get("address")),
                              "enabled": d.get("enabled") is not False} for i, d in enumerate((t.get("destinations") or [])[:12])],
            "returnAfter": after, "incidentRadiusKm": number(t.get("incidentRadiusKm"), 2, 45) or 15,
            "country": text(t.get("country"), 2).upper(),
        },
        "bus": {"apiKey": key("bus"), "routes": routes[:12]},
    }


class Settings:
    def __init__(self, path: Path):
        self.path, self.lock = path, threading.Lock()
        self.now = copy.deepcopy(DEFAULTS)
        if path.exists():  # a damaged file stops the service rather than being replaced with empty settings
            self.now = clean(json.loads(path.read_text(encoding="utf-8")), DEFAULTS)

    def save(self, new: dict) -> dict:
        with self.lock:
            tidy = clean(new, self.now)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent)  # mkstemp makes it readable by us only
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(tidy, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
            self.now = tidy
        return self.shown()

    def shown(self) -> dict:
        out = copy.deepcopy(self.now)
        for s in ("traffic", "bus"):
            out[s]["apiKey"] = SAVED if out[s]["apiKey"] else ""
        return out


# ---- buses

class Buses:
    """Each route is looked up at most every 25 seconds, however many displays ask."""

    def __init__(self):
        self.cache, self.locks, self.lock = {}, {}, threading.Lock()

    def clear(self):
        with self.lock:
            self.cache.clear()

    def once(self, key, seconds, make):
        with self.lock:
            gate = self.locks.setdefault(key, threading.Lock())
        with gate:
            hit = self.cache.get(key)
            if hit and time.monotonic() - hit[0] < seconds:
                return hit[1]
            value = make()
            with self.lock:
                self.cache[key] = (time.monotonic(), value)
            return value

    def shape(self, r, home):
        return self.once(("shape", r["line"], r.get("operator")), 86400, lambda: bus.route_shape(r["line"], r.get("operator") or "", home))

    def route(self, r, key, home, force=False, trial=False, now=None):
        base = {"line": r["line"], "stopName": r.get("stopName") or "", "dashboardTo": r.get("dashboardTo") or "", "trial": trial,
                "windows": r.get("windows") or [], "weekdaysOnly": r.get("weekdaysOnly") is not False}
        if not force and not bus.in_window(r, now or datetime.now()):
            return {**base, "active": False}
        stop = (r.get("stopLat"), r.get("stopLon"))
        at_home = None in stop
        stop = home if at_home else stop
        if None in stop:
            return {**base, "active": True, "error": "Add your home position or the stop's position"}
        try:
            buses = self.once(("live", r["line"], r.get("operator"), stop), 25, lambda: self.look(r, key, stop, home))
        except Exception as exc:  # noqa: BLE001 - the reason goes to the display; it never holds the key
            log.warning("Buses on %s: %s", r["line"], type(exc).__name__)
            return {**base, "active": True, "error": "Couldn't get the buses just now"
                    if not getattr(exc, "code", None) in (401, 403) else "The bus data key wasn't accepted"}
        return {**base, "active": True, "buses": buses, "stop": {"lat": stop[0], "lon": stop[1], "home": at_home}}

    def look(self, r, key, stop, home):
        buses = bus.fetch({**r, "apiKey": key}, stop)["buses"]
        for b in buses:
            b["km"] = round(bus.distance_km(*stop, b["lat"], b["lon"]), 2)
            b["coming"] = bus.heading_for_stop(b, stop)
        try:  # the timetabled and expected times (also says firmly whether a bus has passed)
            bus.match_times(buses, bus.stop_times(self.shape(r, home if None not in home else stop)["serviceId"], stop))
        except Exception as exc:  # noqa: BLE001 - positions still work without times
            log.info("Bus times for %s: %s", r["line"], type(exc).__name__)
        return sorted(buses, key=lambda b: b["km"])


def our_way(route: dict, b: dict) -> bool:
    ways = [w.strip().lower() for w in route.get("dashboardTo", "").split(",") if w.strip()]
    said = f"{b.get('to') or ''} {b.get('direction') or ''}".lower()
    return b.get("coming") is not False and (not ways or any(w in said for w in ways))


# ---- the service

class App:
    def __init__(self, settings: Settings):
        self.settings, self.buses = settings, Buses()

    def home(self):
        h = self.settings.now["home"]
        return (h["lat"], h["lon"])

    def traffic(self, q):
        way = q.get("direction") if q.get("direction") in ("to", "home") else "auto"
        cfg = self.settings.now
        if not traffic.is_configured(cfg):
            return {"configured": False, "demo": traffic.demo_traffic(direction=way)}
        return traffic.get_traffic(cfg, force=q.get("refresh") == "1", direction=way)

    def bus(self, q):
        b = self.settings.now["bus"]
        trial = text(q.get("try"), 8)  # ?try=25&operator=EXMP: any route, now
        if not (b["routes"] or trial):
            return {"configured": False}
        if not b["apiKey"]:
            return {"configured": True, "error": "Add your Bus Open Data key in the Travel service's settings", "routes": []}
        if trial:
            return {"configured": True, **self.buses.route({"line": trial, "operator": text(q.get("operator"), 8)}, b["apiKey"], self.home(), True, True)}
        if "route" in q:
            return {"configured": True, **self.buses.route(self.pick(q), b["apiKey"], self.home(), True)}
        return {"configured": True, "routes": [self.buses.route(r, b["apiKey"], self.home(), q.get("any") == "1") for r in b["routes"]]}

    def pick(self, q):
        routes, i = self.settings.now["bus"]["routes"], q.get("route", "")
        if not re.fullmatch(r"\d{1,2}", i) or int(i) >= len(routes):
            raise LookupError
        return routes[int(i)]

    def shape(self, q):
        r = self.pick(q)
        try:
            return self.buses.shape(r, self.home() if None not in self.home() else None)
        except Exception as exc:  # noqa: BLE001 - the map works without the line
            log.info("Route map for %s: %s", r["line"], type(exc).__name__)
            return {"error": "No map for this route"}

    def next(self, q):
        """Small and already worked out, for ESP devices. Keys only change meaning if v goes up."""
        t, b = self.traffic({}), self.bus({})
        if t.get("configured") is False:
            t = {}
        coming = [(r, x) for r in b.get("routes", []) for x in r.get("buses", []) if our_way(r, x)]
        coming.sort(key=lambda c: c[1]["km"])
        return {"v": 1, "home": bool(t.get("returning")),
                "journeys": [{"nm": j["name"][:20], "min": j["minutes"], "late": max(0, j["minutes"] - j["usualMinutes"]), "st": j["status"]}
                             for j in t.get("journeys", []) if not j.get("error")][:4],
                "buses": [{"ln": r["line"], "to": (x.get("to") or "")[:24], "km": x["km"], "due": x.get("expected"), "late": x.get("lateMinutes")}
                          for r, x in coming[:4]]}


def networks(value: str):
    return [ipaddress.ip_network(n) for n in value.split()]


def at_home(nets, peer: str, forwarded: str = "") -> bool:
    """Every address on the way here must be on a home network, so a visitor through a proxy isn't taken for a home device."""
    for a in [peer, *[h for h in forwarded.split(",") if h.strip()]]:
        try:
            ip = ipaddress.ip_address(a.strip().strip("[]"))
        except ValueError:
            return False
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not any(ip in n for n in nets if n.version == ip.version):
            return False
    return True


def handler(app, nets):
    csp = ("default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version, sys_version = "travel", ""
        timeout = 30

        def run(self, answer):
            try:
                if not at_home(nets, self.client_address[0], self.headers.get("X-Forwarded-For", "")):
                    self.close_connection = True
                    return self.json(403, {"error": "Only available on the home network"})
                answer()
            except ConnectionError:
                pass
            except LookupError:
                self.json(404, {"error": "not found"})
            except ValueError as exc:
                self.json(400, {"error": str(exc)[:200] if self.command == "POST" else "bad request"})
            except Exception:
                log.exception("Request failed: %s", urlsplit(self.path).path)
                self.json(500, {"error": "something went wrong"})

        def do_GET(self):
            self.run(self.get)

        do_HEAD = do_GET

        def get(self):
            url = urlsplit(self.path)
            q = {k: v[-1] for k, v in parse_qs(url.query).items()}
            if url.path in STATIC:
                p = STATIC[url.path]
                return self.reply(200, p.read_bytes(), TYPES[p.suffix])
            if m := re.fullmatch(r"/api/traffic/tile/(base|flow|incidents)/(\d{1,2})/(\d{1,6})/(\d{1,6})\.png", url.path):
                try:
                    png = traffic.tile(app.settings.now, m[1], int(m[2]), int(m[3]), int(m[4]))
                except traffic.TrafficError:
                    raise LookupError from None
                return self.reply(200, png, "image/png", {"Cache-Control": "private, max-age=300"})
            answer = {"/api/traffic": app.traffic, "/api/bus": app.bus, "/api/bus/shape": app.shape, "/api/next": app.next,
                      "/api/settings": lambda q: app.settings.shown(), "/api/health": lambda q: {"ok": True}}.get(url.path)
            if not answer:
                raise LookupError
            self.json(200, answer(q))

        def do_POST(self):
            self.run(self.post)

        def post(self):
            self.close_connection = True  # an unread body mustn't be taken for the next request
            origin = self.headers.get("Origin")
            if self.headers.get_content_type() != "application/json" or (origin and urlsplit(origin).netloc != self.headers.get("Host")):
                return self.json(403, {"error": "Change settings from this service's own page"})
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 < size <= 100_000:
                raise ValueError("The settings are missing or too big")
            if self.path != "/api/settings":
                raise LookupError
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("The settings aren't in the right form")
            try:
                shown = app.settings.save(body)
            except (AttributeError, TypeError, KeyError):
                raise ValueError("The settings aren't in the right form") from None
            app.buses.clear()
            traffic.clear_cache()
            self.json(200, shown)

        def json(self, code, body):
            self.reply(code, json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(), "application/json")

        def reply(self, code, body, kind, headers=None):
            zipped = len(body) > 1500 and "gzip" in self.headers.get("Accept-Encoding", "") and kind != "image/png"
            if zipped:
                body = gzip.compress(body, 5)
            self.send_response(code)
            for k, v in {"Content-Type": kind, "Content-Length": len(body), "Cache-Control": "no-store", "Vary": "Accept-Encoding",
                         "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin", "Content-Security-Policy": csp,
                         **(headers or {})}.items():
                self.send_header(k, str(v))
            if zipped:
                self.send_header("Content-Encoding", "gzip")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def log_message(self, *a):
            pass

    return Handler


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    settings = Settings(Path(os.environ.get("DATA_DIR") or "data") / "settings.json")
    port = int(os.environ.get("PORT") or 8105)
    log.info("Listening on port %d", port)
    ThreadingHTTPServer(("", port), handler(App(settings), networks(os.environ.get("HOME_NETWORKS") or HOME_NETWORKS))).serve_forever()


if __name__ == "__main__":
    main()
