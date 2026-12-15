"""OSRM client: exactly one HTTP call per (start, finish) pair, cached afterwards."""

import logging
from dataclasses import dataclass

import numpy as np
import requests
from django.conf import settings
from django.core.cache import cache

from .errors import RoutingError

logger = logging.getLogger(__name__)
METERS_PER_MILE = 1609.344


@dataclass(frozen=True)
class Route:
    distance_miles: float
    duration_hours: float
    lats: np.ndarray  # full-resolution geometry from OSRM
    lons: np.ndarray


def get_routes(
    start: tuple[float, float], finish: tuple[float, float], alternatives: bool = False
) -> tuple[list[Route], bool]:
    """Return (routes, served_from_cache). `start`/`finish` are (lat, lon).

    One HTTP call either way. With `alternatives`, OSRM adds up to 2 other reasonable
    routes to the same response (often 0 or 1 on long trips); routes[0] is always the
    fastest.
    """
    key = "osrm:%s:%.5f,%.5f;%.5f,%.5f" % ("alt" if alternatives else "one", *start, *finish)
    cached = cache.get(key)
    if cached is not None:
        return cached, True

    cfg = settings.FUEL_ROUTE
    url = "{base}/route/v1/driving/{lon1},{lat1};{lon2},{lat2}".format(
        base=cfg["OSRM_URL"].rstrip("/"), lat1=start[0], lon1=start[1], lat2=finish[0], lon2=finish[1]
    )
    try:
        resp = requests.get(
            url,
            params={
                "overview": "full",
                "geometries": "geojson",
                "steps": "false",
                "alternatives": "3" if alternatives else "false",
            },
            headers={"User-Agent": cfg["USER_AGENT"]},
            timeout=cfg["HTTP_TIMEOUT_SECONDS"],
        )
        payload = resp.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning("OSRM request failed: %s", exc)
        raise RoutingError("The routing service is unavailable, please retry.", status=502) from exc

    if resp.status_code != 200 or payload.get("code") != "Ok" or not payload.get("routes"):
        message = payload.get("message") or payload.get("code") or f"HTTP {resp.status_code}"
        raise RoutingError(f"No drivable route found between these locations ({message}).", status=422)

    routes = []
    for r in payload["routes"]:
        coords = np.asarray(r["geometry"]["coordinates"], dtype=float)  # [[lon, lat], ...]
        routes.append(
            Route(
                distance_miles=r["distance"] / METERS_PER_MILE,
                duration_hours=r["duration"] / 3600,
                lats=coords[:, 1],
                lons=coords[:, 0],
            )
        )
    cache.set(key, routes)
    logger.info("OSRM: %d route(s), fastest %.0f mi", len(routes), routes[0].distance_miles)
    return routes, False
