"""Travel tests. Everything outside is faked. Run: python tests/test_travel.py"""

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "app"))
import bus  # noqa: E402
import server  # noqa: E402
import traffic  # noqa: E402

PLACES = {"home": (51.50, -0.12), "hospital": (51.75, -0.34), "office": (51.45, -0.97)}


def serve(h):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), h)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class FakeTomTom(BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(url.query)
        FakeTomTom.seen.append(url.path)
        if q.get("key") != ["test-key"]:
            return self._send({"error": "bad key"}, 403)
        if url.path.startswith("/search/2/geocode/"):
            name = urllib.parse.unquote(url.path.rsplit("/", 1)[1][:-5]).lower()
            lat, lon = PLACES.get(name, PLACES["office"])
            return self._send({"results": [{"position": {"lat": lat, "lon": lon}, "address": {"freeformAddress": name}}]})
        if url.path.startswith("/routing/1/calculateRoute/"):
            a, b = url.path.split("/")[4].split(":")
            (la, lo), (lb, lob) = (map(float, a.split(",")), map(float, b.split(",")))
            pts = [{"latitude": la + (lb - la) * i / 20, "longitude": lo + (lob - lo) * i / 20} for i in range(21)]
            return self._send({"routes": [{"summary": {"lengthInMeters": 40000, "travelTimeInSeconds": 2040,
                                                       "noTrafficTravelTimeInSeconds": 1500, "historicTrafficTravelTimeInSeconds": 1700,
                                                       "trafficDelayInSeconds": 540, "arrivalTime": "2027-01-04T08:34:00+00:00"},
                                           "legs": [{"points": pts}]}]})
        if url.path == "/traffic/services/5/incidentDetails":
            mid = [(PLACES["home"][1] + PLACES["hospital"][1]) / 2, (PLACES["home"][0] + PLACES["hospital"][0]) / 2]
            return self._send({"incidents": [
                {"geometry": {"type": "Point", "coordinates": [0.9, 52.6]},  # off the routes and far from home
                 "properties": {"iconCategory": 6, "magnitudeOfDelay": 3, "events": [{"description": "Far away"}]}},
                {"geometry": {"type": "Point", "coordinates": [-0.10, 51.49]},  # near home, not on a route
                 "properties": {"iconCategory": 9, "magnitudeOfDelay": 1, "events": [{"description": "Roadworks"}], "roadNumbers": ["A59"]}},
                {"geometry": {"type": "LineString", "coordinates": [mid, [mid[0] + 0.001, mid[1] + 0.0005]]},
                 "properties": {"iconCategory": 1, "magnitudeOfDelay": 2, "delay": 600, "events": [{"description": "Accident"}], "roadNumbers": ["M6"]}},
            ]})
        if "/tile/" in url.path:
            return self._send_raw(b"\x89PNG fake")
        self._send({}, 404)

    def _send(self, obj, code=200):
        self._send_raw(json.dumps(obj).encode(), code)

    def _send_raw(self, body, code=200):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def traffic_cfg(**over):
    return {"traffic": {**server.DEFAULTS["traffic"], "apiKey": "test-key", "home": {"name": "Home", "address": "home"}, "returnAfter": "",
                        "destinations": [{"id": "a", "name": "Hospital", "address": "hospital", "enabled": True},
                                         {"id": "b", "name": "Office", "address": "office", "enabled": True}], **over}}


class Traffic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = serve(FakeTomTom)
        cls.old_api = traffic.API
        traffic.API = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        traffic.API = cls.old_api
        cls.srv.shutdown()

    def setUp(self):
        traffic.clear_cache()

    def test_journeys_and_incidents(self):
        out = traffic.get_traffic(traffic_cfg())
        self.assertFalse(out["returning"])
        work = out["journeys"][0]
        self.assertEqual((work["title"], work["minutes"], work["usualMinutes"], work["delayMinutes"], work["km"]),
                         ("Home → Hospital", 34, 28, 9, 40.0))
        self.assertEqual(work["status"], "heavy")  # 34 min against 25 free-flowing
        kinds = [(i["description"], i["onRoute"]) for i in out["incidents"]]
        self.assertEqual(kinds, [("Accident", True), ("Roadworks", False)])  # far-away one dropped, on-route first
        self.assertEqual(out["incidents"][0]["routes"], ["Hospital"])  # says which journey it's on
        self.assertEqual(out["incidents"][1]["routes"], [])

    def test_direction_can_be_chosen(self):
        cfg = traffic_cfg(returnAfter="00:00")  # automatic would be towards home
        out = traffic.get_traffic(cfg, direction="to")
        self.assertFalse(out["returning"])
        self.assertTrue(out["autoReturning"])
        self.assertEqual(out["journeys"][1]["title"], "Home → Office")
        self.assertTrue(traffic.get_traffic(traffic_cfg(returnAfter="23:59"), direction="home")["returning"])

    def test_journeys_home_in_the_afternoon(self):
        out = traffic.get_traffic(traffic_cfg(returnAfter="00:00"))
        self.assertTrue(out["returning"])
        self.assertEqual(out["journeys"][1]["title"], "Office → Home")

    def test_bad_key_is_explained_without_leaking_it(self):
        out = traffic.get_traffic(traffic_cfg(apiKey="wrong-key"))
        self.assertIn("didn't accept the API key", out["error"])
        self.assertNotIn("wrong-key", json.dumps(out))

    def test_results_are_cached(self):
        traffic.get_traffic(traffic_cfg())
        before = len(FakeTomTom.seen)
        traffic.get_traffic(traffic_cfg())
        self.assertEqual(len(FakeTomTom.seen), before)

    def test_tiles(self):
        cfg = traffic_cfg()
        self.assertTrue(traffic.tile(cfg, "flow", 10, 505, 330).startswith(b"\x89PNG"))
        with self.assertRaises(traffic.TrafficError):
            traffic.tile(cfg, "flow", 3, 9, 0)
        with self.assertRaises(traffic.TrafficError):
            traffic.tile(cfg, "satellite", 3, 1, 1)

    def test_status_words(self):
        self.assertEqual(traffic.status_for(1560, 1500, 60), "clear")
        self.assertEqual(traffic.status_for(1800, 1500, 300), "slow")
        self.assertEqual(traffic.status_for(2400, 1500, 900), "heavy")



class BusFeed(unittest.TestCase):
    XML = """<?xml version="1.0" encoding="UTF-8"?>
<Siri xmlns="http://www.siri.org.uk/siri" version="2.0"><ServiceDelivery><VehicleMonitoringDelivery>
<VehicleActivity><RecordedAtTime>2027-01-06T07:50:00+00:00</RecordedAtTime><MonitoredVehicleJourney>
<LineRef>901</LineRef><DirectionRef>outbound</DirectionRef><PublishedLineName>901</PublishedLineName>
<OriginName>Aville</OriginName><DestinationName>Btown_School</DestinationName>
<VehicleLocation><Longitude>-0.10</Longitude><Latitude>51.50</Latitude></VehicleLocation><Bearing>90.0</Bearing>
<VehicleRef>33</VehicleRef></MonitoredVehicleJourney></VehicleActivity>
<VehicleActivity><RecordedAtTime>2027-01-06T07:00:00+00:00</RecordedAtTime><MonitoredVehicleJourney>
<LineRef>901</LineRef><PublishedLineName>901</PublishedLineName>
<VehicleLocation><Longitude>-0.10</Longitude><Latitude>51.50</Latitude></VehicleLocation></MonitoredVehicleJourney></VehicleActivity>
<VehicleActivity><RecordedAtTime>2027-01-06T07:50:00+00:00</RecordedAtTime><MonitoredVehicleJourney>
<LineRef>14</LineRef><PublishedLineName>14</PublishedLineName>
<VehicleLocation><Longitude>-0.10</Longitude><Latitude>51.50</Latitude></VehicleLocation></MonitoredVehicleJourney></VehicleActivity>
</VehicleMonitoringDelivery></ServiceDelivery></Siri>"""

    def test_keeps_fresh_buses_on_the_route(self):
        from datetime import timezone
        now = datetime(2027, 1, 6, 7, 50, 30, tzinfo=timezone.utc)
        found = bus.parse_vehicles(self.XML, "901", now)
        self.assertEqual(len(found), 1)  # the stale one and the 14 are left out
        self.assertEqual(found[0]["to"], "Btown School")
        self.assertEqual(found[0]["vehicle"], "33")

    def test_refuses_entity_tricks(self):
        with self.assertRaises(ValueError):
            bus.parse_vehicles('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><x/>', "901")

    def test_school_run_windows(self):
        bc = {"weekdaysOnly": True, "windows": ["07:00-09:00", "15:00-17:00"]}
        self.assertTrue(bus.in_window(bc, datetime(2027, 1, 6, 7, 30)))  # a Wednesday
        self.assertFalse(bus.in_window(bc, datetime(2027, 1, 6, 12, 0)))
        self.assertFalse(bus.in_window(bc, datetime(2027, 1, 9, 7, 30)))  # Saturday

    def test_distance(self):
        self.assertAlmostEqual(bus.distance_km(51.50, -0.10, 51.51, -0.10), 1.11, places=1)


class BusRoutes(unittest.TestCase):
    def test_no_windows_means_all_day(self):
        self.assertTrue(bus.in_window({"weekdaysOnly": False, "windows": []}, datetime(2027, 1, 9, 13, 0)))
        self.assertFalse(bus.in_window({"windows": []}, datetime(2027, 1, 9, 13, 0)))  # weekdays only by default


class BusTowardsStop(unittest.TestCase):
    def test_pointing_and_moving(self):
        stop = (51.51, -0.15)
        b = {"line": "25", "vehicle": "T1", "lat": 51.50, "lon": -0.15, "bearing": 0.0, "km": 1.11}
        self.assertTrue(bus.heading_for_stop(b, stop))  # pointing at the stop
        self.assertFalse(bus.heading_for_stop({**b, "vehicle": "T2", "bearing": 180.0}, stop))
        # Once seen before, the change in distance wins over which way it points.
        self.assertFalse(bus.heading_for_stop({**b, "km": 1.4}, stop))
        self.assertTrue(bus.heading_for_stop({**b, "vehicle": "T3", "km": 0.1, "bearing": 180.0}, stop))  # at the stop


class BusTimesAtStop(unittest.TestCase):
    def test_times_match_by_registration_and_mark_passed(self):
        buses = [
            {"vehicle": "AB12CDE", "lat": 51.50, "lon": -0.15, "coming": None},
            {"vehicle": "AB12CDF", "lat": 51.56, "lon": -0.08, "coming": True},
        ]
        times = [
            {"reg": "AB12CDE", "lat": 51.50, "lon": -0.15, "passed": False, "scheduled": "09:51", "expected": "09:54", "lateMinutes": 3},
            {"reg": "AB12CDF", "lat": 51.56, "lon": -0.08, "passed": True},
        ]
        bus.match_times(buses, times)
        self.assertEqual((buses[0]["scheduled"], buses[0]["expected"], buses[0]["coming"]), ("09:51", "09:54", True))
        self.assertFalse(buses[1]["coming"])

    def test_late_time_rolls_on(self):
        self.assertEqual(bus._hhmm_plus("09:58", 254), "10:02")


class Service(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.file = Path(self.dir.name) / "settings.json"
        self.app = server.App(server.Settings(self.file))
        self.srv = serve(server.handler(self.app, server.networks(server.HOME_NETWORKS)))
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        traffic.clear_cache()
        for name in ("fetch", "stop_times", "route_shape"):
            self.addCleanup(setattr, bus, name, getattr(bus, name))
        self.asked = 0

        def fetch(r, stop):
            self.asked += 1
            time.sleep(0.05)
            return {"buses": [{"line": r["line"], "vehicle": v, "lat": 51.5 + d, "lon": -0.1, "bearing": 180.0, "to": to, "direction": "", "km": 0}
                              for v, d, to in (("A", 0.02, "Btown"), ("B", 0.01, "Ctown"))]}
        bus.fetch = fetch
        bus.stop_times = lambda sid, stop: [{"reg": "A", "lat": 51.52, "lon": -0.1, "passed": False, "scheduled": "09:51", "expected": "09:54", "lateMinutes": 3}]
        bus.route_shape = lambda line, op, near: {"line": line, "serviceId": 7, "lines": [], "stops": []}

    def call(self, path, body=None, headers=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_port}{path}", None if body is None else json.dumps(body).encode(),
                                     {**({"Content-Type": "application/json"} if body is not None else {}), **(headers or {})})
        try:
            with urllib.request.urlopen(req) as r:
                raw, code = r.read(), r.status
        except urllib.error.HTTPError as e:
            with e:
                raw, code = e.read(), e.code
        return code, json.loads(raw) if raw[:1] in b"{[" else raw

    def setup_buses(self, **route):
        return self.call("/api/settings", {"home": {"lat": "51.5", "lon": "-0.1"}, "bus": {"apiKey": "bus-key", "routes": [
            {"line": "901", "operator": "exmp", "weekdaysOnly": False, "windows": [], **route}]}})

    def test_before_setup(self):
        self.assertEqual(self.call("/api/bus"), (200, {"configured": False}))
        code, d = self.call("/api/traffic?direction=home")
        self.assertEqual((code, d["configured"], d["demo"]["returning"]), (200, False, True))
        self.assertEqual(self.call("/api/next")[1], {"v": 1, "home": False, "journeys": [], "buses": []})
        self.assertIn(b"<title>Travel", self.call("/")[1])

    def test_keys_stay_here_and_survive_a_save(self):
        code, shown = self.setup_buses()
        self.assertEqual((code, shown["bus"]["apiKey"], shown["traffic"]["apiKey"]), (200, "__saved__", ""))
        self.assertNotIn("bus-key", json.dumps(self.call("/api/settings")[1]))
        self.call("/api/settings", shown)
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8"))["bus"]["apiKey"], "bus-key")
        self.assertEqual(server.Settings(self.file).now["bus"]["routes"][0]["operator"], "EXMP")

    def test_bad_settings_change_nothing(self):
        self.setup_buses()
        before = self.file.read_bytes()
        for body in ({"traffic": {"returnAfter": "teatime"}}, {"bus": {"routes": [{"line": "1", "windows": ["soon"]}]}}, {"bus": {"routes": [3]}}, {"home": 4}, [1]):
            self.assertEqual(self.call("/api/settings", body)[0], 400, body)
        self.assertEqual(self.file.read_bytes(), before)

    def test_only_this_page_on_the_home_network(self):
        outside = {"X-Forwarded-For": "81.2.69.160"}
        for path in ("/", "/api/settings", "/api/traffic", "/api/next"):
            self.assertEqual(self.call(path, headers=outside)[0], 403, path)
        self.assertEqual(self.call("/api/settings", {"home": {}}, outside)[0], 403)
        self.assertEqual(self.call("/api/settings", {"home": {}}, {"Origin": "http://elsewhere.example"})[0], 403)
        self.assertEqual(self.call("/api/settings", {"home": {}}, {"Content-Type": "text/plain"})[0], 403)

    def test_buses_with_times(self):
        self.setup_buses()
        r = self.call("/api/bus")[1]["routes"][0]
        self.assertEqual([(b["vehicle"], b["km"], b["coming"], b.get("expected")) for b in r["buses"]], [("B", 1.11, True, None), ("A", 2.22, True, "09:54")])
        self.assertTrue(r["stop"]["home"])
        self.assertEqual(self.call("/api/bus?route=0")[1]["line"], "901")
        self.assertEqual(self.call("/api/bus?route=5")[0], 404)
        self.assertEqual(self.call("/api/bus/shape?route=0")[1]["serviceId"], 7)

    def test_many_displays_one_lookup(self):
        self.setup_buses()
        self.asked = 0
        ts = [threading.Thread(target=self.call, args=("/api/bus",)) for _ in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(self.asked, 1)

    def test_outside_its_times_nothing_is_asked(self):
        self.setup_buses(windows=["03:00-03:01"])
        with_time = self.app.buses.route(self.app.settings.now["bus"]["routes"][0], "k", (51.5, -0.1), now=datetime(2027, 1, 6, 12, 0))
        self.assertEqual((with_time["active"], self.asked), (False, 0))
        self.assertEqual(len(self.call("/api/bus?any=1")[1]["routes"][0]["buses"]), 2)

    def test_no_position(self):
        self.call("/api/settings", {"bus": {"apiKey": "k", "routes": [{"line": "901", "weekdaysOnly": False}]}})
        self.assertIn("position", self.call("/api/bus")[1]["routes"][0]["error"])

    def test_failure_hides_the_key(self):
        def fail(r, stop):
            raise OSError(f"could not open ?api_key={r['apiKey']}")
        self.setup_buses()
        bus.fetch = fail
        d = self.call("/api/bus")[1]
        self.assertTrue(d["routes"][0]["error"])
        self.assertNotIn("bus-key", json.dumps(d))

    def test_small_reply(self):
        self.setup_buses(dashboardTo="btown")
        d = self.call("/api/next")[1]
        self.assertEqual(d["buses"], [{"ln": "901", "to": "Btown", "km": 2.22, "due": "09:54", "late": 3}])
        self.assertLess(len(json.dumps(d)), 1000)


if __name__ == "__main__":
    unittest.main()
