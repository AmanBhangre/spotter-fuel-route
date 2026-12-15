"""In-memory, numpy-backed copy of the FuelStation table (≈7k rows, loaded once per process)."""

import threading
from dataclasses import dataclass

import numpy as np

from routing.models import FuelStation


@dataclass
class StationIndex:
    ids: np.ndarray
    lats: np.ndarray
    lons: np.ndarray
    prices: np.ndarray
    meta: list[dict]  # parallel to the arrays

    def __len__(self):
        return len(self.ids)

    def in_bbox(self, min_lat, max_lat, min_lon, max_lon) -> np.ndarray:
        return np.flatnonzero(
            (self.lats >= min_lat) & (self.lats <= max_lat) & (self.lons >= min_lon) & (self.lons <= max_lon)
        )


_index: StationIndex | None = None
_lock = threading.Lock()


def get_station_index() -> StationIndex:
    global _index
    if _index is None:
        with _lock:
            if _index is None:
                rows = list(
                    FuelStation.objects.values("id", "opis_id", "name", "address", "city", "state", "price",
                                               "latitude", "longitude")
                )
                _index = StationIndex(
                    ids=np.array([r["id"] for r in rows], dtype=np.int64),
                    lats=np.array([r["latitude"] for r in rows], dtype=float),
                    lons=np.array([r["longitude"] for r in rows], dtype=float),
                    prices=np.array([float(r["price"]) for r in rows], dtype=float),
                    meta=rows,
                )
    return _index


def reset_station_index():
    """Drop the cached index (tests, or after reloading stations)."""
    global _index
    with _lock:
        _index = None
