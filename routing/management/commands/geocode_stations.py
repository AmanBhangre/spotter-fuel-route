"""
One-time preprocessing: attach coordinates to every truck stop in the price CSV.

The price file only has City/State, so stations are geocoded to their city using the
public-domain US Census Gazetteer (places + county subdivisions). The handful of
unincorporated communities the Gazetteer does not list are looked up once through
Nominatim (rate limited to 1 req/s, results cached on disk).

Outputs (committed to the repo, so the API never geocodes stations at runtime):
  data/stations_geocoded.csv  -> loaded into the DB by `load_stations`
  data/us_places.csv          -> local "City, ST" lookup for start/finish inputs
"""

import csv
import io
import json
import time
import zipfile
from pathlib import Path

import requests
from django.conf import settings
from django.core.management.base import BaseCommand

from routing.services.names import gazetteer_keys, normalize_place

GAZETTEER_URLS = [
    "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/2024_Gaz_place_national.zip",
    "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/2024_Gaz_cousubs_national.zip",
]
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "fuel-route-planner-assessment/1.0"


class Command(BaseCommand):
    help = "Geocode the fuel price CSV (Census Gazetteer + Nominatim fallback)."

    def add_arguments(self, parser):
        parser.add_argument("--no-fallback", action="store_true", help="Skip Nominatim lookups for unmatched cities.")

    def handle(self, *args, **opts):
        data_dir: Path = settings.DATA_DIR
        raw_dir = data_dir / "raw"
        raw_dir.mkdir(parents=True, exist_ok=True)

        places_index, us_places = self._load_gazetteer(raw_dir)
        self._write_us_places(data_dir / "us_places.csv", us_places)
        us_states = {state for _, state in places_index}

        cache_path = raw_dir / "nominatim_cache.json"
        cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}

        rows_in = list(csv.DictReader(open(settings.FUEL_PRICES_CSV, newline="", encoding="utf-8")))
        out, unmatched, skipped_non_us = [], set(), 0
        for row in rows_in:
            city, state = row["City"].strip(), row["State"].strip()
            if state not in us_states:
                skipped_non_us += 1  # Canadian provinces etc. - the task is USA only
                continue
            coords = places_index.get((normalize_place(city), state))
            source = "census"
            if coords is None:
                key = f"{city}|{state}"
                if key not in cache and not opts["no_fallback"]:
                    cache[key] = self._nominatim(city, state)
                    cache_path.write_text(json.dumps(cache, indent=1))
                coords, source = cache.get(key), "nominatim"
            if coords is None:
                unmatched.add((city, state))
                continue
            out.append(
                {
                    "opis_id": row["OPIS Truckstop ID"].strip(),
                    "name": row["Truckstop Name"].strip(),
                    "address": row["Address"].strip(),
                    "city": city,
                    "state": state,
                    "rack_id": row["Rack ID"].strip(),
                    "price": round(float(row["Retail Price"]), 4),
                    "lat": round(coords[0], 6),
                    "lon": round(coords[1], 6),
                    "geocode_source": source,
                }
            )

        out_path = data_dir / "stations_geocoded.csv"
        with open(out_path, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(out[0].keys()))
            writer.writeheader()
            writer.writerows(out)

        self.stdout.write(
            self.style.SUCCESS(
                f"Geocoded {len(out)} US stations -> {out_path.name} "
                f"(skipped {skipped_non_us} non-US rows, {len(unmatched)} cities unresolved)"
            )
        )
        if unmatched:
            self.stdout.write("Unresolved: " + ", ".join(f"{c}, {s}" for c, s in sorted(unmatched)))

    # ------------------------------------------------------------------ helpers
    def _load_gazetteer(self, raw_dir: Path):
        index: dict[tuple[str, str], tuple[float, float]] = {}
        us_places: list[dict] = []
        for i, url in enumerate(GAZETTEER_URLS):
            zip_path = raw_dir / url.rsplit("/", 1)[-1]
            if not zip_path.exists():
                self.stdout.write(f"Downloading {zip_path.name} ...")
                resp = requests.get(url, timeout=120, headers={"User-Agent": USER_AGENT})
                resp.raise_for_status()
                zip_path.write_bytes(resp.content)
            with zipfile.ZipFile(zip_path) as zf:
                text = zf.read(zf.namelist()[0]).decode("latin-1")
            for raw in csv.DictReader(io.StringIO(text), delimiter="\t"):
                r = {k.strip(): (v or "").strip() for k, v in raw.items()}
                state, latlon = r["USPS"], (float(r["INTPTLAT"]), float(r["INTPTLONG"]))
                keys = gazetteer_keys(r["NAME"])
                for key in keys:
                    index.setdefault((key, state), latlon)
                if i == 0:  # incorporated places / CDPs feed the start/finish lookup
                    for key in keys:  # "Nashville-Davidson metropolitan government" -> nashville, ...
                        us_places.append(
                            {"key": key, "state": state, "name": r["NAME"], "lat": latlon[0], "lon": latlon[1],
                             "land_sqmi": r["ALAND_SQMI"]}
                        )
        return index, us_places

    @staticmethod
    def _write_us_places(path: Path, places: list[dict]):
        # When two places normalize to the same key keep the larger one (e.g. a city over a tiny CDP).
        best: dict[tuple[str, str], dict] = {}
        for p in places:
            k = (p["key"], p["state"])
            if k not in best or float(p["land_sqmi"]) > float(best[k]["land_sqmi"]):
                best[k] = p
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["key", "state", "name", "lat", "lon"])
            for p in sorted(best.values(), key=lambda p: (p["state"], p["key"])):
                w.writerow([p["key"], p["state"], p["name"], p["lat"], p["lon"]])

    def _nominatim(self, city: str, state: str):
        time.sleep(1.1)  # Nominatim usage policy: max 1 request per second
        try:
            resp = requests.get(
                NOMINATIM_URL,
                params={"city": city, "state": state, "country": "USA", "format": "json", "limit": 1},
                headers={"User-Agent": USER_AGENT},
                timeout=20,
            )
            resp.raise_for_status()
            hits = resp.json()
            if not hits:  # retry as free text, e.g. "Pueblo Of Acoma, NM"
                time.sleep(1.1)
                resp = requests.get(
                    NOMINATIM_URL,
                    params={"q": f"{city}, {state}, USA", "format": "json", "limit": 1},
                    headers={"User-Agent": USER_AGENT},
                    timeout=20,
                )
                hits = resp.json()
            self.stdout.write(f"  nominatim {city}, {state}: {'ok' if hits else 'not found'}")
            return (float(hits[0]["lat"]), float(hits[0]["lon"])) if hits else None
        except requests.RequestException as exc:
            self.stderr.write(f"  nominatim {city}, {state} failed: {exc}")
            return None
