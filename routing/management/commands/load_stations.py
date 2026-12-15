import csv
from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from routing.models import FuelStation


class Command(BaseCommand):
    help = "Load data/stations_geocoded.csv into the database (replaces existing rows)."

    def handle(self, *args, **opts):
        path = settings.STATIONS_GEOCODED_CSV
        with open(path, newline="") as f:
            rows = list(csv.DictReader(f))

        # The source file lists some stations twice (e.g. "PILOT TRAVEL CENTER #1243" and
        # "PILOT #1243"); keep one row per OPIS id, with its lowest price.
        best: dict[str, dict] = {}
        for r in rows:
            cur = best.get(r["opis_id"])
            if cur is None or float(r["price"]) < float(cur["price"]):
                best[r["opis_id"]] = r

        stations = [
            FuelStation(
                opis_id=int(r["opis_id"]),
                name=r["name"],
                address=r["address"],
                city=r["city"],
                state=r["state"],
                rack_id=int(r["rack_id"]) if r["rack_id"] else None,
                price=Decimal(r["price"]),
                latitude=float(r["lat"]),
                longitude=float(r["lon"]),
                geocode_source=r["geocode_source"],
            )
            for r in best.values()
        ]
        with transaction.atomic():
            FuelStation.objects.all().delete()
            FuelStation.objects.bulk_create(stations, batch_size=1000)
        self.stdout.write(self.style.SUCCESS(f"Loaded {len(stations)} stations ({len(rows)} rows in file)."))
