from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from django.test import TestCase

from routing.models import FuelStation
from routing.services.locations import resolve
from routing.services.names import gazetteer_keys, normalize_place
from routing.services.station_index import reset_station_index


def osrm_response(*routes):
    """routes: (coords, miles, hours) tuples, fastest first; a bare (coords, miles) pair also works."""
    if routes and not isinstance(routes[0], tuple):
        routes = ((routes[0], routes[1], routes[1] / 60),)
    resp = mock.Mock(status_code=200)
    resp.json.return_value = {
        "code": "Ok",
        "routes": [{"distance": miles * 1609.344, "duration": hours * 3600,
                    "geometry": {"type": "LineString", "coordinates": coords}} for coords, miles, hours in routes],
    }
    return resp


# A straight east-west line along latitude 40, about 53 miles per degree of longitude.
LINE = [[-100.0 + k * 0.5, 40.0] for k in range(41)]  # -100 -> -80, ~1060 miles
# A slower alternative that bends north through latitude 41 (about 69 miles away from LINE).
NORTH = [[-100.0, 40.0]] + [[-99.0 + k * 0.5, 41.0] for k in range(37)] + [[-80.0, 40.0]]


class RouteApiTests(TestCase):
    def setUp(self):
        cache.clear()
        reset_station_index()
        stations = [
            ("CHEAP STOP", -95.0, "2.5000"),
            ("PRICEY STOP", -94.9, "4.0000"),
            ("MIDWAY", -90.0, "3.0000"),
            ("FAR AWAY", -90.0, "1.0000"),  # same longitude but 300 miles north: outside corridor
            ("LATE", -86.0, "3.2000"),
            ("NORTH CHEAP A", -95.0, "1.5000"),  # only near the NORTH alternative
            ("NORTH CHEAP B", -88.0, "1.5000"),
        ]
        lat = {"FAR AWAY": 44.4, "NORTH CHEAP A": 41.0, "NORTH CHEAP B": 41.0}
        for k, (name, lon, price) in enumerate(stations):
            FuelStation.objects.create(
                opis_id=k + 1, name=name, address="I-80", city="Town", state="NE", price=Decimal(price),
                latitude=lat.get(name, 40.0), longitude=lon,
            )

    def tearDown(self):
        reset_station_index()

    @mock.patch("routing.services.routing_client.requests.get")
    def test_plans_route_with_single_routing_call(self, get):
        get.return_value = osrm_response(LINE, 1060)
        resp = self.client.get("/api/route/", {"start": "40,-100", "finish": "40,-80"})
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual(get.call_count, 1)
        self.assertEqual(body["meta"]["routing_api_calls"], 1)
        names = [s["station"]["name"] for s in body["fuel_stops"]]
        self.assertNotIn("FAR AWAY", names)
        self.assertNotIn("PRICEY STOP", names)
        self.assertIn("CHEAP STOP", names)
        self.assertGreater(body["summary"]["total_fuel_cost"], 0)
        self.assertAlmostEqual(
            body["summary"]["total_fuel_cost"], sum(s["cost"] for s in body["fuel_stops"]), places=1
        )
        kinds = [f["properties"]["kind"] for f in body["map"]["features"]]
        self.assertEqual(kinds[:3], ["route", "start", "finish"])
        self.assertIn("/api/route/map/?", body["map"]["html_url"])

        # Same trip again (or its map page) is served from cache: no new routing call.
        again = self.client.get("/api/route/", {"start": "40,-100", "finish": "40,-80"}).json()
        self.assertEqual(again["meta"]["routing_api_calls"], 0)
        self.assertEqual(self.client.get("/api/route/map/", {"start": "40,-100", "finish": "40,-80"}).status_code, 200)
        self.assertEqual(get.call_count, 1)

    @mock.patch("routing.services.routing_client.requests.get")
    def test_default_uses_fastest_route_only(self, get):
        get.return_value = osrm_response(LINE, 1060)
        body = self.client.get("/api/route/", {"start": "40,-100", "finish": "40,-80"}).json()
        self.assertEqual(get.call_args.kwargs["params"]["alternatives"], "false")
        self.assertNotIn("route_comparison", body)

    @mock.patch("routing.services.routing_client.requests.get")
    def test_compare_routes_picks_cheapest_fuel_in_one_call(self, get):
        get.return_value = osrm_response((LINE, 1060, 16.0), (NORTH, 1100, 17.0))
        body = self.client.get(
            "/api/route/", {"start": "40,-100", "finish": "40,-80", "compare_routes": "true"}
        ).json()
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.kwargs["params"]["alternatives"], "3")
        options = body["route_comparison"]
        self.assertEqual([o["chosen"] for o in options], [False, True])
        self.assertLess(options[1]["total_fuel_cost"], options[0]["total_fuel_cost"])
        self.assertEqual(body["route"]["distance_miles"], 1100.0)
        self.assertEqual({s["station"]["name"] for s in body["fuel_stops"]}, {"NORTH CHEAP A", "NORTH CHEAP B"})
        self.assertEqual(options[1]["extra_hours_vs_fastest"], 1.0)
        self.assertIn("compare_routes=True", body["map"]["html_url"])

    @mock.patch("routing.services.routing_client.requests.get")
    def test_compare_routes_skips_impossible_alternative(self, get):
        # A detour far to the south with no stations at all.
        south = [[-100.0, 40.0], [-90.0, 33.0], [-80.0, 40.0]]
        get.return_value = osrm_response((LINE, 1060, 16.0), (south, 1300, 20.0))
        body = self.client.get("/api/route/", {"start": "40,-100", "finish": "40,-80", "compare_routes": "1"}).json()
        self.assertTrue(body["route_comparison"][0]["chosen"])
        self.assertIn("error", body["route_comparison"][1])

    @mock.patch("routing.services.routing_client.requests.get")
    def test_post_json(self, get):
        get.return_value = osrm_response(LINE, 1060)
        resp = self.client.post("/api/route/", {"start": "40,-100", "finish": "40,-80", "stop_penalty": 0},
                                content_type="application/json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["meta"]["stop_penalty_usd"], 0)

    def test_validation_errors(self):
        self.assertEqual(self.client.get("/api/route/", {"finish": "Dallas, TX"}).status_code, 400)
        self.assertEqual(self.client.get("/api/route/", {"start": "51.5,-0.12", "finish": "Dallas, TX"}).status_code, 400)
        bad = self.client.get("/api/route/", {"start": "Dallas, TX", "finish": "Austin, TX", "start_fuel_percent": "x"})
        self.assertEqual(bad.status_code, 400)
        bad = self.client.get("/api/route/", {"start": "Dallas, TX", "finish": "Austin, TX", "compare_routes": "maybe"})
        self.assertEqual(bad.status_code, 400)
        same = self.client.get("/api/route/", {"start": "Dallas, TX", "finish": "dallas, tx"})
        self.assertEqual(same.status_code, 400)

    @mock.patch("routing.services.routing_client.requests.get")
    def test_no_route(self, get):
        resp = mock.Mock(status_code=400)
        resp.json.return_value = {"code": "NoRoute", "message": "Impossible route"}
        get.return_value = resp
        r = self.client.get("/api/route/", {"start": "40,-100", "finish": "21.3,-157.8"})
        self.assertEqual(r.status_code, 422)

    def test_health(self):
        self.assertEqual(self.client.get("/api/health/").json(), {"status": "ok", "stations_loaded": 7})


class LocationTests(TestCase):
    @mock.patch("routing.services.locations.requests.get")
    def test_city_state_resolves_locally(self, get):
        for query in ["Dallas, TX", "dallas, texas", "St. Louis, MO", "Saint Louis, MO", "Nashville, TN", "Boise, ID"]:
            loc = resolve(query, "start")
            self.assertEqual(loc.source, "local_gazetteer", query)
        get.assert_not_called()
        self.assertAlmostEqual(resolve("Dallas, TX", "start").lat, 32.79, delta=0.2)

    def test_coordinates(self):
        loc = resolve(" 32.7767 , -96.797 ", "start")
        self.assertEqual((loc.lat, loc.lon, loc.source), (32.7767, -96.797, "coordinates"))


class NameTests(TestCase):
    def test_normalize(self):
        self.assertEqual(normalize_place("Mc Kees Rocks"), normalize_place("McKees Rocks"))
        self.assertEqual(normalize_place("Sainte Genevieve"), normalize_place("Ste. Genevieve"))
        self.assertEqual(normalize_place("Ft. Worth"), normalize_place("Fort Worth"))

    def test_gazetteer_keys(self):
        self.assertIn(normalize_place("Bay City"), gazetteer_keys("Bay City city"))
        self.assertIn(normalize_place("Athens"), gazetteer_keys("Athens-Clarke County unified government (balance)"))
