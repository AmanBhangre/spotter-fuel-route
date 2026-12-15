"""Orchestrates one trip plan: geocode -> 1 routing call -> station corridor -> optimise -> response."""

import math
import time
from dataclasses import dataclass

import numpy as np
from django.conf import settings

from . import geo
from .errors import RoutingError
from .locations import resolve
from .optimizer import Candidate, FuelPlan, plan_fuel_stops
from .routing_client import Route, get_routes
from .station_index import StationIndex, get_station_index

PROJECTION_STEP_MILES = 0.5
MAX_OUTPUT_POINTS = 2000


@dataclass
class RoutePlan:
    route: Route
    fuel_plan: FuelPlan
    offsets: dict[int, float]  # station index -> miles off the route
    candidates: int
    r_lats: np.ndarray  # route resampled every PROJECTION_STEP_MILES
    r_lons: np.ndarray

    def objective(self, stop_penalty: float) -> float:
        """What the optimiser minimises: fuel cost plus the planning-only per-stop penalty."""
        return self.fuel_plan.total_cost + stop_penalty * len(self.fuel_plan.purchases)


def plan_trip(
    start: str,
    finish: str,
    start_fuel_percent: float = 100.0,
    corridor_miles: float | None = None,
    stop_penalty: float | None = None,
    compare_routes: bool = False,
) -> dict:
    t0 = time.perf_counter()
    cfg = settings.FUEL_ROUTE
    range_miles, mpg = float(cfg["VEHICLE_RANGE_MILES"]), float(cfg["MPG"])
    corridor = float(corridor_miles if corridor_miles is not None else cfg["CORRIDOR_MILES"])
    penalty = float(stop_penalty if stop_penalty is not None else cfg["STOP_PENALTY_USD"])
    start_fuel_miles = range_miles * start_fuel_percent / 100.0

    origin, destination = resolve(start, "start"), resolve(finish, "finish")
    if geo.haversine_miles(origin.lat, origin.lon, destination.lat, destination.lon) < 0.1:
        raise RoutingError("'start' and 'finish' are the same place.")

    routes, from_cache = get_routes((origin.lat, origin.lon), (destination.lat, destination.lon), compare_routes)
    t_route = time.perf_counter()

    stations = get_station_index()
    plans: list[RoutePlan | None] = []
    errors: list[str | None] = []
    for route in routes:
        try:
            plans.append(_plan_on_route(route, stations, corridor, range_miles, mpg, start_fuel_miles, penalty))
            errors.append(None)
        except RoutingError as exc:  # e.g. an alternative with a 600-mile gap between stations
            plans.append(None)
            errors.append(exc.message)

    feasible = [k for k, p in enumerate(plans) if p is not None]
    if not feasible:
        raise RoutingError(errors[0], status=422)
    # Default: the fastest route. With compare_routes: the cheapest plan, ties going to the faster route.
    chosen_idx = min(feasible, key=lambda k: (round(plans[k].objective(penalty), 2), routes[k].duration_hours))
    chosen = plans[chosen_idx]

    stops = _stops(chosen, stations)
    summary = {
        "total_fuel_cost": round(chosen.fuel_plan.total_cost, 2),
        "total_gallons_purchased": round(chosen.fuel_plan.total_gallons, 2),
        "number_of_fuel_stops": len(stops),
        "average_price_paid": (
            round(chosen.fuel_plan.total_cost / chosen.fuel_plan.total_gallons, 4) if stops else None
        ),
        "trip_gallons_used": round(chosen.route.distance_miles / mpg, 2),
    }

    step = max(1, math.ceil(len(chosen.r_lats) / MAX_OUTPUT_POINTS))
    line = [[round(float(lo), 5), round(float(la), 5)] for la, lo in zip(chosen.r_lats[::step], chosen.r_lons[::step])]
    line.append([round(float(chosen.r_lons[-1]), 5), round(float(chosen.r_lats[-1]), 5)])

    result = {
        "start": origin.as_dict(),
        "finish": destination.as_dict(),
        "route": {
            "distance_miles": round(chosen.route.distance_miles, 1),
            "duration_hours": round(chosen.route.duration_hours, 2),
        },
        "vehicle": {"range_miles": range_miles, "mpg": mpg, "start_fuel_percent": start_fuel_percent},
        "summary": summary,
        "fuel_stops": stops,
        "map": _geojson(line, origin, destination, stops),
        "meta": {
            "routing_api_calls": 0 if from_cache else 1,
            "stations_in_corridor": chosen.candidates,
            "corridor_miles": corridor,
            "stop_penalty_usd": penalty,
            "routing_ms": round((t_route - t0) * 1000, 1),
            "compute_ms": round((time.perf_counter() - t_route) * 1000, 1),
        },
    }
    if compare_routes:
        fastest = routes[0]
        result["route_comparison"] = [
            {
                "option": k + 1,
                "chosen": k == chosen_idx,
                "distance_miles": round(r.distance_miles, 1),
                "duration_hours": round(r.duration_hours, 2),
                "extra_hours_vs_fastest": round(r.duration_hours - fastest.duration_hours, 2),
                **(
                    {
                        "total_fuel_cost": round(p.fuel_plan.total_cost, 2),
                        "number_of_fuel_stops": len(p.fuel_plan.purchases),
                    }
                    if p is not None
                    else {"error": err}
                ),
            }
            for k, (r, p, err) in enumerate(zip(routes, plans, errors))
        ]
    return result


def _plan_on_route(route, stations: StationIndex, corridor, range_miles, mpg, start_fuel_miles, penalty) -> RoutePlan:
    # Uniformly resampled route used both for projection and for the response geometry.
    r_lats, r_lons, marks = geo.resample_polyline(route.lats, route.lons, PROJECTION_STEP_MILES)
    # Polyline length and OSRM's road distance differ slightly; report miles in road distance.
    scale = route.distance_miles / marks[-1] if marks[-1] > 0 else 1.0

    lat_pad = corridor / 69.0
    lon_pad = corridor / (69.0 * max(math.cos(math.radians(float(np.max(np.abs(r_lats))))), 0.2))
    near = stations.in_bbox(r_lats.min() - lat_pad, r_lats.max() + lat_pad, r_lons.min() - lon_pad, r_lons.max() + lon_pad)

    candidates: list[Candidate] = []
    offsets: dict[int, float] = {}
    if len(near):
        miles, offset = geo.project_onto_route(r_lats, r_lons, marks, stations.lats[near], stations.lons[near])
        # Several stations share a city centroid; only the cheapest one per location can matter.
        best_at: dict[tuple[float, float], int] = {}
        mile_of: dict[int, float] = {}
        for k in np.flatnonzero(offset <= corridor):
            s = int(near[k])
            loc = (stations.lats[s], stations.lons[s])
            if loc not in best_at or stations.prices[s] < stations.prices[best_at[loc]]:
                best_at[loc] = s
                offsets[s] = float(offset[k])
                mile_of[s] = float(miles[k]) * scale
        candidates = [Candidate(mile_of[s], float(stations.prices[s]), s) for s in best_at.values()]

    fuel_plan = plan_fuel_stops(
        candidates,
        total_miles=route.distance_miles,
        range_miles=range_miles,
        mpg=mpg,
        start_fuel_miles=start_fuel_miles,
        stop_penalty=penalty,
    )
    return RoutePlan(route, fuel_plan, offsets, len(candidates), r_lats, r_lons)


def _stops(plan: RoutePlan, stations: StationIndex) -> list[dict]:
    stops = []
    for n, p in enumerate(plan.fuel_plan.purchases, start=1):
        meta = stations.meta[p.candidate.ref]
        stops.append(
            {
                "stop_number": n,
                "station": {
                    "id": meta["id"],
                    "opis_id": meta["opis_id"],
                    "name": meta["name"],
                    "address": meta["address"],
                    "city": meta["city"],
                    "state": meta["state"],
                    "lat": round(float(meta["latitude"]), 6),
                    "lon": round(float(meta["longitude"]), 6),
                },
                "route_mile": round(p.candidate.mile, 1),
                "off_route_miles": round(plan.offsets[p.candidate.ref], 1),
                "price_per_gallon": round(p.candidate.price, 4),
                "fuel_on_arrival_miles": round(p.fuel_on_arrival_miles, 1),
                "gallons": round(p.gallons, 2),
                "cost": round(p.cost, 2),
            }
        )
    return stops


def _geojson(line, origin, destination, stops) -> dict:
    def point(lon, lat, props):
        return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]}, "properties": props}

    features = [
        {"type": "Feature", "geometry": {"type": "LineString", "coordinates": line}, "properties": {"kind": "route"}},
        point(origin.lon, origin.lat, {"kind": "start", "label": origin.label}),
        point(destination.lon, destination.lat, {"kind": "finish", "label": destination.label}),
    ]
    for s in stops:
        features.append(
            point(
                s["station"]["lon"],
                s["station"]["lat"],
                {
                    "kind": "fuel_stop",
                    "stop_number": s["stop_number"],
                    "name": s["station"]["name"],
                    "city": f'{s["station"]["city"]}, {s["station"]["state"]}',
                    "price_per_gallon": s["price_per_gallon"],
                    "gallons": s["gallons"],
                    "cost": s["cost"],
                    "route_mile": s["route_mile"],
                },
            )
        )
    return {"type": "FeatureCollection", "features": features}
