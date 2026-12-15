"""Turn user input ("Dallas, TX", "32.78,-96.80", "Chicago, Illinois") into coordinates.

City/state inputs are resolved from a local copy of the US Census Gazetteer, so the common
case needs no network call at all. Anything else (street addresses, landmarks) falls back
to a single Nominatim lookup.
"""

import csv
import re
import threading
from dataclasses import dataclass

import requests
from django.conf import settings
from django.core.cache import cache

from .errors import RoutingError
from .names import display_name, normalize_place

STATE_NAMES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO",
    "connecticut": "CT", "delaware": "DE", "district of columbia": "DC", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA",
    "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO", "montana": "MT",
    "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM",
    "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}
STATE_CODES = set(STATE_NAMES.values())
_LATLON = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")
# Generous box around the 50 states (Hawaii to Maine, Florida Keys to Alaska).
US_BOUNDS = {"lat": (18.0, 72.0), "lon": (-180.0, -66.0)}

_places: dict[tuple[str, str], tuple[str, float, float]] | None = None
_lock = threading.Lock()


@dataclass(frozen=True)
class Location:
    query: str
    label: str
    lat: float
    lon: float
    source: str  # "coordinates" | "local_gazetteer" | "nominatim"

    def as_dict(self):
        return {"query": self.query, "label": self.label, "lat": round(self.lat, 6), "lon": round(self.lon, 6),
                "resolved_by": self.source}


def _load_places():
    global _places
    if _places is None:
        with _lock:
            if _places is None:
                table = {}
                with open(settings.US_PLACES_CSV, newline="") as f:
                    for r in csv.DictReader(f):
                        table[(r["key"], r["state"])] = (r["name"], float(r["lat"]), float(r["lon"]))
                _places = table
    return _places


def _in_us(lat: float, lon: float) -> bool:
    return US_BOUNDS["lat"][0] <= lat <= US_BOUNDS["lat"][1] and US_BOUNDS["lon"][0] <= lon <= US_BOUNDS["lon"][1]


def resolve(query: str, field: str) -> Location:
    query = (query or "").strip()
    if not query:
        raise RoutingError(f"'{field}' is required, e.g. \"Dallas, TX\" or \"32.7767,-96.7970\".")
    if len(query) > 200:
        raise RoutingError(f"'{field}' is too long.")

    m = _LATLON.match(query)
    if m:
        lat, lon = float(m.group(1)), float(m.group(2))
        if not _in_us(lat, lon):
            raise RoutingError(f"'{field}' must be inside the USA (expected \"lat,lon\").")
        return Location(query, f"{lat:.5f},{lon:.5f}", lat, lon, "coordinates")

    parts = [p.strip() for p in query.rsplit(",", 1)]
    if len(parts) == 2:
        city, state = parts[0], parts[1].upper().removesuffix(" USA").strip()
        state = STATE_NAMES.get(state.lower(), state)
        if state in STATE_CODES:
            places, key = _load_places(), normalize_place(city)
            # Census calls some cities "<Name> City" (Boise City, ID; Carson City, NV).
            hit = places.get((key, state)) or places.get((key + "city", state))
            if hit:
                name, lat, lon = hit
                return Location(query, f"{display_name(name)}, {state}", lat, lon, "local_gazetteer")

    return _nominatim(query, field)


def _nominatim(query: str, field: str) -> Location:
    key = "geocode:" + query.lower()
    hit = cache.get(key)
    if hit is None:
        cfg = settings.FUEL_ROUTE
        try:
            resp = requests.get(
                cfg["NOMINATIM_URL"],
                params={"q": query, "format": "json", "limit": 1, "countrycodes": "us"},
                headers={"User-Agent": cfg["USER_AGENT"]},
                timeout=cfg["HTTP_TIMEOUT_SECONDS"],
            )
            resp.raise_for_status()
            results = resp.json()
        except (requests.RequestException, ValueError) as exc:
            raise RoutingError("The geocoding service is unavailable, please retry.", status=502) from exc
        if not results:
            raise RoutingError(f"Could not find '{query}' in the USA ({field}).", status=422)
        hit = (results[0].get("display_name", query), float(results[0]["lat"]), float(results[0]["lon"]))
        cache.set(key, hit)
    label, lat, lon = hit
    if not _in_us(lat, lon):
        raise RoutingError(f"'{field}' must be inside the USA.", status=422)
    return Location(query, label, lat, lon, "nominatim")
