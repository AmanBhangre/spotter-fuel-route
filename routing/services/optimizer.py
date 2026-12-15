"""Choosing where to refuel along a fixed route.

Problem: stations at known positions along the route with known prices, a tank good for
`range_miles`, fuel used at a constant rate. Minimise money spent on fuel, plus an
optional fixed `stop_penalty` per stop so the plan does not stop five times to save
eleven cents (with `stop_penalty=0` the result is the pure minimum-cost plan).

`plan_fuel_stops` is an exact dynamic program. It relies on the classic property of this
problem (Khuller, Malekian & Mestre, "To fill or not to fill", 2007): some optimal plan
only ever makes one of two purchases at a stop:
  * fill the tank, or
  * buy just enough to reach the next stop with an empty tank.
So the fuel left when arriving at a stop is always 0, "full tank minus the distance from
the stop where we filled", or what was left at the start. After a fill-up the tank is full
whatever it held, so each station keeps a single "cheapest total after filling here"
value, and the "buy just enough to reach j" transitions reduce to a prefix-minimum that
numpy evaluates for all j at once: O(n * k) for n stations with k in range of each other.

`greedy_min_cost` is the textbook O(n*k) greedy for stop_penalty == 0. It is kept as an
independent reference that the test-suite checks the DP against.
"""


import numpy as np
from dataclasses import dataclass, field

from .errors import RoutingError

_EPS = 1e-6


@dataclass(frozen=True)
class Candidate:
    mile: float  # position along the route
    price: float  # USD per gallon
    ref: int  # caller's identifier, passed through untouched


@dataclass
class Purchase:
    candidate: Candidate
    gallons: float
    cost: float
    fuel_on_arrival_miles: float


@dataclass
class FuelPlan:
    purchases: list[Purchase] = field(default_factory=list)

    @property
    def total_gallons(self) -> float:
        return sum(p.gallons for p in self.purchases)

    @property
    def total_cost(self) -> float:
        return sum(p.cost for p in self.purchases)


def _prepare(candidates, total_miles, range_miles, start_fuel_miles):
    stations = sorted((c for c in candidates if 0 <= c.mile <= total_miles), key=lambda c: (c.mile, c.price))
    fuel = min(start_fuel_miles, range_miles)
    if total_miles > fuel + _EPS and (not stations or stations[0].mile > fuel + _EPS):
        first = f"{stations[0].mile:.0f}" if stations else "none"
        raise RoutingError(
            "Not enough starting fuel to reach the first fuel station "
            f"(first station at mile {first}, starting range {fuel:.0f} mi).",
            status=422,
        )
    return stations, fuel


def _unreachable(stations, total_miles, range_miles):
    marks = [0.0] + [s.mile for s in stations] + [total_miles]
    gap_at = max(range(len(marks) - 1), key=lambda k: marks[k + 1] - marks[k])
    gap = marks[gap_at + 1] - marks[gap_at]
    return RoutingError(
        f"No fuel station within {range_miles:.0f} miles after mile {marks[gap_at]:.0f} "
        f"(gap of {gap:.0f} miles); the trip is not possible with this range.",
        status=422,
    )


def plan_fuel_stops(
    candidates: list[Candidate],
    total_miles: float,
    range_miles: float,
    mpg: float,
    start_fuel_miles: float,
    stop_penalty: float = 0.0,
) -> FuelPlan:
    stations, fuel0 = _prepare(candidates, total_miles, range_miles, start_fuel_miles)
    if total_miles <= fuel0 + _EPS:
        return FuelPlan()

    n = len(stations)
    pos = np.array([s.mile for s in stations] + [total_miles])  # node n is the destination
    price = np.array([s.price for s in stations]) / mpg  # USD per mile of range
    R = range_miles
    reach = np.searchsorted(pos, pos + R + _EPS, side="right") - 1  # last node reachable on a full tank
    first_in_range = np.searchsorted(pos, pos - R - _EPS, side="left")  # first node that can reach i

    # A way of *arriving* at node i is described by an int `src`:
    #   START (-1): straight from the trip start, tank holds fuel0 - pos[i]
    #   EMPTY (-2): bought just enough at the previous stop, tank is empty
    #   p >= 0    : filled the tank at station p, tank holds R - (pos[i] - pos[p])
    # empty_cost[i] / empty_from[i]: cheapest EMPTY arrival at i and (stop, src at that stop).
    # fill_cost[p] / fill_src[p]: cheapest total after filling up at p and the arrival it used.
    START, EMPTY = -1, -2
    INF = float("inf")
    empty_cost = np.full(n + 1, INF)
    empty_from: list[tuple[int, int] | None] = [None] * (n + 1)
    fill_cost = np.full(n, INF)
    fill_src = np.zeros(n, dtype=np.int64)

    def arrival_fuel(i: int, src: int) -> float:
        if src == START:
            return fuel0 - pos[i]
        if src == EMPTY:
            return 0.0
        return R - (pos[i] - pos[src])

    for i in range(n):
        # Every way of arriving at i: (src, fuel in tank, cost so far).
        ps = np.arange(first_in_range[i], i)
        ps = ps[np.isfinite(fill_cost[ps])]
        srcs = [ps]
        fuels = [R - (pos[i] - pos[ps])]
        costs = [fill_cost[ps]]
        if np.isfinite(empty_cost[i]):
            srcs.append(np.array([EMPTY])), fuels.append(np.array([0.0])), costs.append(np.array([empty_cost[i]]))
        if pos[i] <= fuel0 + _EPS:
            srcs.append(np.array([START])), fuels.append(np.array([fuel0 - pos[i]])), costs.append(np.array([0.0]))
        src, fuel, cost = np.concatenate(srcs), np.concatenate(fuels), np.concatenate(costs)
        if not len(src):
            continue  # station unreachable under any plan

        # Option 1: fill the tank here. The tank is full afterwards whatever it held, so
        # only the cheapest way of getting here matters.
        bought = R - fuel
        total = cost + bought * price[i] + np.where(bought > _EPS, stop_penalty, 0.0)
        k = int(np.argmin(total))
        fill_cost[i], fill_src[i] = total[k], src[k]

        # Option 2: buy just enough to reach node j (arriving empty), for every j in range.
        # cost_j = cost + (d_ij - fuel) * price  needs fuel < d_ij, so with arrivals sorted by
        # fuel this is d_ij * price + prefix-min(cost - fuel * price).
        order = np.argsort(fuel, kind="stable")
        fuel_sorted = fuel[order]
        base = cost[order] - fuel_sorted * price[i]
        prefix_min = np.minimum.accumulate(base)
        is_new_min = base <= prefix_min
        prefix_arg = np.maximum.accumulate(np.where(is_new_min, np.arange(len(base)), 0))

        js = np.arange(i + 1, reach[i] + 1)
        if not len(js):
            continue
        d = pos[js] - pos[i]
        usable = np.searchsorted(fuel_sorted, d - _EPS, side="left")  # arrivals with fuel < d
        ok = usable > 0
        js, d, usable = js[ok], d[ok], usable[ok]
        cand = prefix_min[usable - 1] + d * price[i] + stop_penalty
        better = cand < empty_cost[js] - 1e-9
        for j, c, u in zip(js[better], cand[better], usable[better]):
            empty_cost[j] = c
            empty_from[j] = (i, int(src[order[prefix_arg[u - 1]]]))

    if not np.isfinite(empty_cost[n]):
        raise _unreachable(stations, total_miles, range_miles)

    # Walk back from the destination, turning each step into a purchase.
    purchases: list[Purchase] = []
    node, src = n, EMPTY
    while src != START:
        if src == EMPTY:
            stop, stop_src = empty_from[node]
            fuel_at_stop = arrival_fuel(stop, stop_src)
            miles_bought = pos[node] - pos[stop] - fuel_at_stop
        else:  # filled at station `src`
            stop, stop_src = src, int(fill_src[src])
            fuel_at_stop = arrival_fuel(stop, stop_src)
            miles_bought = R - fuel_at_stop
        if miles_bought > _EPS:
            gallons = miles_bought / mpg
            s = stations[stop]
            purchases.append(Purchase(s, gallons, gallons * s.price, float(fuel_at_stop)))
        node, src = stop, stop_src
    purchases.reverse()
    return FuelPlan(purchases)


def greedy_min_cost(
    candidates: list[Candidate], total_miles: float, range_miles: float, mpg: float, start_fuel_miles: float
) -> FuelPlan:
    """Reference implementation of the classic greedy (exact when there is no stop penalty)."""
    stations, fuel = _prepare(candidates, total_miles, range_miles, start_fuel_miles)
    plan = FuelPlan()
    if total_miles <= fuel + _EPS:
        return plan
    n, i = len(stations), 0
    fuel -= stations[0].mile
    while True:
        here = stations[i]
        remaining = total_miles - here.mile
        if remaining <= fuel + _EPS:
            return plan
        reachable = [j for j in range(i + 1, n) if stations[j].mile - here.mile <= range_miles + _EPS]
        cheaper = next((j for j in reachable if stations[j].price < here.price), None)
        if cheaper is not None:
            target, buy = cheaper, max(0.0, stations[cheaper].mile - here.mile - fuel)
        elif remaining <= range_miles + _EPS:
            target, buy = None, remaining - fuel
        elif reachable:
            target = min(reachable, key=lambda k: (stations[k].price, -stations[k].mile))
            buy = range_miles - fuel
        else:
            raise _unreachable(stations, total_miles, range_miles)
        if buy > _EPS:
            plan.purchases.append(Purchase(here, buy / mpg, buy / mpg * here.price, fuel))
            fuel += buy
        if target is None:
            return plan
        fuel -= stations[target].mile - here.mile
        i = target
