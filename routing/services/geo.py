"""Vectorised geometry helpers (numpy only, no GIS stack required)."""

import numpy as np

EARTH_RADIUS_MILES = 3958.8


def haversine_miles(lat1, lon1, lat2, lon2):
    """Great-circle distance in miles; accepts scalars or numpy arrays (broadcasts)."""
    lat1, lon1, lat2, lon2 = map(np.radians, (lat1, lon1, lat2, lon2))
    a = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return 2 * EARTH_RADIUS_MILES * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))


def cumulative_miles(lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
    """Distance along a polyline at each vertex (first vertex = 0)."""
    seg = haversine_miles(lats[:-1], lons[:-1], lats[1:], lons[1:])
    return np.concatenate([[0.0], np.cumsum(seg)])


def resample_polyline(lats: np.ndarray, lons: np.ndarray, step_miles: float):
    """Points every `step_miles` along the polyline, plus the exact end point.

    OSRM returns very uneven vertex spacing (dense in cities, one vertex per 10+ miles on
    straight interstates); a uniform resample makes nearest-vertex projection accurate
    to +/- step/2 everywhere.
    """
    cum = cumulative_miles(lats, lons)
    total = float(cum[-1])
    if total == 0:
        return lats[:1].copy(), lons[:1].copy(), np.zeros(1)
    marks = np.append(np.arange(0.0, total, step_miles), total)
    return np.interp(marks, cum, lats), np.interp(marks, cum, lons), marks


def to_unit_vectors(lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
    lat, lon = np.radians(lats), np.radians(lons)
    return np.column_stack([np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)])


def project_onto_route(route_lats, route_lons, route_marks, pt_lats, pt_lons, chunk: int = 512):
    """For each point return (miles along route of the closest route sample, distance off-route in miles).

    Nearest neighbour by maximum dot product of unit vectors (= minimum great-circle
    distance), processed in chunks to bound memory.
    """
    route_xyz = to_unit_vectors(route_lats, route_lons)
    pts_xyz = to_unit_vectors(pt_lats, pt_lons)
    nearest = np.empty(len(pts_xyz), dtype=np.int64)
    best_dot = np.empty(len(pts_xyz))
    for start in range(0, len(pts_xyz), chunk):
        dots = pts_xyz[start : start + chunk] @ route_xyz.T
        idx = dots.argmax(axis=1)
        nearest[start : start + chunk] = idx
        best_dot[start : start + chunk] = dots[np.arange(len(idx)), idx]
    offset = EARTH_RADIUS_MILES * np.arccos(np.clip(best_dot, -1.0, 1.0))
    return route_marks[nearest], offset
