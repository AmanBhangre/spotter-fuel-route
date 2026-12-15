# Fuel Route Planner API

A Django API that takes a start and finish location in the USA and returns:

- the driving route, as a map (GeoJSON, plus an interactive Leaflet page)
- where to stop for fuel along the way, chosen to minimise what you pay (500 mile range)
- the total money spent on fuel (10 miles per gallon)

Fuel prices come from the provided OPIS truck stop file. Routing uses the free public
[OSRM](https://project-osrm.org/) server and needs **exactly one routing call per new trip**
(repeat trips: zero, they are cached).

```
GET /api/route/?start=New York, NY&finish=Los Angeles, CA

  2,810 mi · 6 fuel stops · $705.67 · ~0.1 s of compute after the single OSRM call
```

![Map view](docs/map.png)

## Quick start

Requires Python 3.12+ (Django 6.1).

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py load_stations     # loads data/stations_geocoded.csv (~1 s)
python manage.py runserver
```

Then open <http://localhost:8000/> for the map, or call the API:

```bash
curl "http://localhost:8000/api/route/?start=Dallas,%20TX&finish=Denver,%20CO"
```

Run the tests with `python manage.py test routing`.

## API

### `GET /api/route/` (or `POST` with a JSON body)

| Parameter | Default | Description |
|---|---|---|
| `start`, `finish` | required | `"City, ST"`, `"City, State"`, `"lat,lon"`, or any US address |
| `start_fuel_percent` | `100` | How full the tank is at the start (0–100) |
| `stop_penalty` | `5` | Planning cost in USD per stop, never added to the reported cost (see below). `0` = pure cheapest plan |
| `corridor_miles` | `10` | How far from the route line a station may be |
| `compare_routes` | `false` | Optional. Also ask OSRM for alternative routes (same single call) and use the one with the cheapest fuel plan. See below |

Response (abridged):

```jsonc
{
  "start":  {"query": "New York, NY", "label": "New York, NY", "lat": 40.66, "lon": -73.94, "resolved_by": "local_gazetteer"},
  "finish": {"query": "Los Angeles, CA", "label": "Los Angeles, CA", "lat": 34.02, "lon": -118.41, "resolved_by": "local_gazetteer"},
  "route":  {"distance_miles": 2810.5, "duration_hours": 50.26},
  "vehicle": {"range_miles": 500.0, "mpg": 10.0, "start_fuel_percent": 100.0},
  "summary": {
    "total_fuel_cost": 705.67,          // USD actually spent at the stops below
    "total_gallons_purchased": 231.05,
    "number_of_fuel_stops": 6,
    "average_price_paid": 3.0542,
    "trip_gallons_used": 281.05         // distance / mpg (the difference was in the tank at the start)
  },
  "fuel_stops": [
    {
      "stop_number": 1,
      "station": {"opis_id": 72445, "name": "SHEETZ #639", "address": "I-80 Exit 223", "city": "Youngstown", "state": "OH", "lat": 41.10, "lon": -80.65},
      "route_mile": 396.1, "off_route_miles": 3.8,
      "price_per_gallon": 3.059, "fuel_on_arrival_miles": 103.9,
      "gallons": 35.68, "cost": 109.15
    }
    // ...
  ],
  "map": {
    "type": "FeatureCollection",        // route LineString + start/finish/fuel stop Points, drop into any map
    "features": [...],
    "html_url": "http://localhost:8000/api/route/map/?start=..."
  },
  "meta": {"routing_api_calls": 1, "stations_in_corridor": 232, "routing_ms": 1370.7, "compute_ms": 113.9, ...}
}
```

With `compare_routes=true` the response also has a `route_comparison` list:

```jsonc
"route_comparison": [
  {"option": 1, "chosen": false, "distance_miles": 2810.5, "duration_hours": 50.26, "extra_hours_vs_fastest": 0.0,  "total_fuel_cost": 705.67, "number_of_fuel_stops": 6},
  {"option": 2, "chosen": true,  "distance_miles": 2810.4, "duration_hours": 50.41, "extra_hours_vs_fastest": 0.16, "total_fuel_cost": 688.79, "number_of_fuel_stops": 5}
]
```

Errors return `{"error": "..."}` with `400` (bad input), `422` (no drivable route, or a gap between
stations longer than the vehicle's range) or `502` (routing service down).

### `GET /api/route/map/`

Same parameters; renders the plan on a Leaflet/OpenStreetMap page with numbered fuel stops.
The route comes from the cache, so opening the map after calling the API adds no routing call.

### `GET /api/health/`

## How it works

```
start/finish ──► resolve locations ──► 1 × OSRM route ──► stations near the route ──► optimise ──► JSON + GeoJSON
                  (local Gazetteer)     (cached)           (numpy, in memory)         (exact DP)
```

**1. Geocoding the price file (offline, once).** The CSV has no coordinates, only city and
state. `python manage.py geocode_stations` matches each city to the public-domain US Census
Gazetteer (places + county subdivisions), normalising names (`Mc Kees Rocks` = `McKees Rocks`,
`Ste. Genevieve` = `Sainte Genevieve`, `Nashville-Davidson (balance)` = `Nashville`). That
resolves 97% of stations; the remaining 232 unincorporated communities were looked up once
via Nominatim. The 620 Canadian rows are dropped (the task is US only). The result,
`data/stations_geocoded.csv`, is committed, so the API never geocodes stations at runtime.
Duplicate rows for the same OPIS ID are merged, keeping the lowest price (6,626 stations).

**2. Resolving start and finish without a network call.** `"City, ST"` and `"lat,lon"` are
resolved from a local Census place table (`data/us_places.csv`). Only free-form inputs such
as street addresses fall back to Nominatim.

**3. One routing call.** OSRM returns the full route geometry, distance and duration in one
request. Routes are cached by coordinates, so repeat queries and the map page make no call at all.

**4. Stations along the route.** All stations live in numpy arrays loaded once per process.
A bounding box around the route narrows them down. The route is resampled every 0.5 miles,
and each station is projected to its nearest sample (vectorised dot products of unit
vectors), giving its *mile along the route* and its *distance off the route*. Stations
within `corridor_miles` qualify; at each location only the cheapest one is kept.

**5. Choosing stops.** This is the classic "gas station problem" on a line. Plain
cheapest-first greedy is optimal but impractical: it will stop to buy 1.2 gallons to save 4
cents (15 stops from New York to Los Angeles). So the optimiser is an exact dynamic program
that also charges a small *planning-only* penalty per stop (`stop_penalty`, default $5):

- It uses the known result that some optimal plan only ever **fills the tank** or **buys
  just enough to reach the next stop**, so the fuel left on arrival takes only a few values.
- After a fill-up the tank is full whatever it held, so each station needs a single
  "cheapest total after filling here" value. The "buy just enough to reach station j"
  transitions become a prefix-minimum that numpy evaluates for all j at once.

That is O(n·k) for n stations with k in range of each other, and runs in 10–110 ms for
coast-to-coast routes. For New York → Los Angeles the penalty cuts 15 stops to 6 for
$7.04 more (+1%). With `stop_penalty=0` it returns the pure minimum cost.

Correctness is tested three ways: hand-worked cases, agreement with a textbook greedy
reference on 1,500 random instances (no penalty), and agreement with an exhaustive search
on 300 random instances with penalties, with each plan replayed to check the tank never runs
dry or overflows.

**6. Optional: comparing routes (`compare_routes=true`).** By default the API does what the
task describes: it takes the fastest route and picks the cheapest stops *along* it. With
`compare_routes=true` it asks OSRM for alternatives in the **same single request**
(`alternatives=3`), plans fuel on each route, and returns the one with the lowest fuel cost
(by the same rule as stop selection, ties going to the faster route). OSRM's alternatives are
near-equally fast roads, not fuel-aware detours, and on many trips there are none, so this
finds savings when they exist without making extra calls:

| Route | Fastest route | Cheapest alternative |
|---|---|---|
| New York → Los Angeles | $705.67, 6 stops (I-80) | **$688.79**, 5 stops (I-70/I-44/I-40), +10 min |
| Chicago → Miami | **$241.13**, 3 stops | $262.81, +1.25 h, so the fastest is kept |
| Dallas → Denver | **$79.50**, 1 stop | $110.56, +0.6 h, so the fastest is kept |

## Performance

| Route | Distance | Stops | Fuel cost | First request | Repeat |
|---|---|---|---|---|---|
| New York, NY → Los Angeles, CA | 2,810 mi | 6 | $705.67 | OSRM ~1.4 s + 114 ms | 59 ms |
| Seattle, WA → Boston, MA | 3,043 mi | 7 | $795.64 | OSRM ~1.4 s + 57 ms | 43 ms |
| Chicago, IL → Miami, FL | 1,344 mi | 3 | $241.13 | OSRM ~1.5 s + 29 ms | 18 ms |
| Dallas, TX → Denver, CO | 779 mi | 1 | $79.50 | OSRM ~1.1 s + 10 ms | 7 ms |

Almost all of a first request is the public OSRM demo server. Self-hosting OSRM (set
`OSRM_URL`) or swapping the cache for Redis are the obvious production steps.

## Assumptions and limitations

- **The vehicle starts with a full tank** (`start_fuel_percent=100`), so `total_fuel_cost` is
  what is spent *during* the trip. Use `start_fuel_percent=0` to buy everything en route (this
  needs a station at the start).
- **Stations are located at their city's centre**, because the file has no coordinates. The
  addresses ("I-80 Exit 223") show they are on the interstate, so a 10-mile corridor is used.
  The few miles of detour to the pump are not counted against the range.
- Prices are treated as fixed (the snapshot in the file). Taxes and fees are not modelled.
- The public OSRM and Nominatim servers are rate-limited and meant for light use; a production
  deployment would self-host them or use a paid provider.

## Project layout

```
config/                         settings (FUEL_ROUTE block), urls
routing/
  models.py                     FuelStation
  views.py                      /api/route/, /api/route/map/, /api/health/
  services/
    planner.py                  orchestration + response
    optimizer.py                exact DP (and the greedy reference)
    geo.py                      haversine, resampling, projection onto the route
    routing_client.py           OSRM, one call, cached
    locations.py                "City, ST" / "lat,lon" / address -> coordinates
    station_index.py            numpy station arrays, loaded once
    names.py                    place-name normalisation
  management/commands/
    geocode_stations.py         one-time: CSV -> data/stations_geocoded.csv
    load_stations.py            data/stations_geocoded.csv -> database
  tests/
data/                           price file, geocoded stations, US places table
postman_collection.json         ready-made requests for Postman
```
