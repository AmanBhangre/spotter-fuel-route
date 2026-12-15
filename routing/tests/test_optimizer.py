import heapq
import random

from django.test import SimpleTestCase

from routing.services.errors import RoutingError
from routing.services.optimizer import Candidate, greedy_min_cost, plan_fuel_stops

MPG = 10


def plan(stations, total, range_miles=500, start=500, penalty=0.0):
    cands = [Candidate(mile, price, k) for k, (mile, price) in enumerate(stations)]
    return plan_fuel_stops(cands, total_miles=total, range_miles=range_miles, mpg=MPG,
                           start_fuel_miles=start, stop_penalty=penalty)


def simulate(result, total, range_miles, start):
    """Drive the plan and assert it is physically possible."""
    fuel, here = start, 0.0
    for p in result.purchases:
        fuel -= p.candidate.mile - here
        here = p.candidate.mile
        assert fuel >= -1e-6, "ran dry"
        assert abs(fuel - p.fuel_on_arrival_miles) < 1e-6
        fuel += p.gallons * MPG
        assert fuel <= range_miles + 1e-6, "overfilled"
    assert fuel - (total - here) >= -1e-6, "ran dry before destination"


def brute_force(stations, total, range_miles, start, penalty, unit=10):
    """Exhaustive search over integer fuel units (exact when all inputs are multiples of `unit`)."""
    pts = sorted(stations)
    best_end, seen = float("inf"), set()
    heap = [(0.0, -1, start // unit)]
    while heap:
        cost, i, f = heapq.heappop(heap)
        if (i, f) in seen:
            continue
        seen.add((i, f))
        here = 0 if i < 0 else pts[i][0]
        for b in [0] if i < 0 else range(0, range_miles // unit - f + 1):
            nf = f + b
            nc = cost + (b * unit / MPG * pts[i][1] + (penalty if b else 0) if i >= 0 else 0)
            if total - here <= nf * unit:
                best_end = min(best_end, nc)
            for j in range(i + 1, len(pts)):
                d = pts[j][0] - here
                if d > nf * unit:
                    break
                heapq.heappush(heap, (nc, j, nf - round(d / unit)))
    return None if best_end == float("inf") else best_end


class OptimizerTests(SimpleTestCase):
    def test_no_stop_needed_within_range(self):
        self.assertEqual(plan([(100, 3.0)], total=400).purchases, [])

    def test_fills_at_cheap_station_and_tops_up_minimally_at_expensive_one(self):
        # 900 miles, start full. Cheap at 300, expensive at 700.
        result = plan([(300, 2.0), (700, 5.0)], total=900)
        simulate(result, 900, 500, 500)
        # Arrive at 300 with 200 mi left and fill (30 gal at $2); arrive at 700 with 100 mi and
        # buy only the last 100 mi (10 gal at $5).
        self.assertEqual([(p.candidate.mile, round(p.gallons, 6)) for p in result.purchases], [(300, 30), (700, 10)])
        self.assertAlmostEqual(result.total_cost, 110)

    def test_skips_expensive_station_when_cheap_one_covers_the_rest(self):
        result = plan([(300, 2.0), (700, 5.0)], total=800)
        self.assertEqual([p.candidate.mile for p in result.purchases], [300])
        self.assertAlmostEqual(result.total_cost, 60)

    def test_buys_only_enough_to_reach_cheaper_station(self):
        # Expensive station first, cheap one 400 miles later.
        result = plan([(450, 5.0), (850, 2.0)], total=1200, start=500)
        simulate(result, 1200, 500, 500)
        first, second = result.purchases
        self.assertAlmostEqual(first.gallons, 35)  # arrive with 50, need 400 -> buy 350 mi
        self.assertAlmostEqual(second.gallons, 35)  # arrive empty, need 350 to finish

    def test_stop_penalty_trades_cents_for_fewer_stops(self):
        # Empty tank at a $3.00 station, a $2.99 one five miles on: the pure minimum buys
        # half a gallon to get there; a $5 stop penalty just fills up at the first one.
        stations = [(0, 3.00), (5, 2.99)]
        cheap = plan(stations, total=400, start=0)
        fewer = plan(stations, total=400, start=0, penalty=5)
        self.assertEqual(len(cheap.purchases), 2)
        self.assertLess(len(fewer.purchases), len(cheap.purchases))
        self.assertLessEqual(cheap.total_cost, fewer.total_cost)

    def test_gap_longer_than_range_is_an_error(self):
        with self.assertRaises(RoutingError) as ctx:
            plan([(100, 3.0), (700, 3.0)], total=900)
        self.assertEqual(ctx.exception.status, 422)

    def test_empty_start_without_station_at_origin_is_an_error(self):
        with self.assertRaises(RoutingError):
            plan([(50, 3.0)], total=600, start=0)

    def test_matches_greedy_reference_without_penalty(self):
        rng = random.Random(1)
        checked = 0
        for _ in range(1500):
            total, rng_miles = rng.uniform(50, 3000), rng.choice([100, 300, 500])
            cands = [Candidate(rng.uniform(0, total), round(rng.uniform(2.5, 4), 3), k)
                     for k in range(rng.randint(0, 60))]
            start = rng.choice([rng_miles, rng_miles * rng.random(), 0])
            try:
                expected = greedy_min_cost(cands, total, rng_miles, MPG, start).total_cost
            except RoutingError:
                with self.assertRaises(RoutingError):
                    plan_fuel_stops(cands, total_miles=total, range_miles=rng_miles, mpg=MPG, start_fuel_miles=start)
                continue
            got = plan_fuel_stops(cands, total_miles=total, range_miles=rng_miles, mpg=MPG, start_fuel_miles=start)
            self.assertAlmostEqual(got.total_cost, expected, places=6)
            checked += 1
        self.assertGreater(checked, 300)

    def test_matches_brute_force_with_penalty(self):
        rng = random.Random(7)
        for _ in range(300):
            total = rng.choice(range(120, 500, 10))
            stations = [(rng.randrange(0, total, 10), round(rng.uniform(2.5, 4), 2)) for _ in range(rng.randint(3, 10))]
            penalty, start = rng.choice([0, 1, 5, 20]), rng.choice([100, 50, 30])
            expected = brute_force(stations, total, 100, start, penalty)
            try:
                got = plan(stations, total, range_miles=100, start=start, penalty=penalty)
            except RoutingError:
                self.assertIsNone(expected)
                continue
            simulate(got, total, 100, start)
            self.assertAlmostEqual(got.total_cost + penalty * len(got.purchases), expected, places=6)
