"""Tests for the rainfall-total layer (pipeline/rain_total_layer.py). Needs numpy and scipy. Synthetic
grid, no network. Run: python3 pipeline/test_rain_total_layer.py"""
import datetime as dt
import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import manual_compose as M  # noqa: E402
import rain_total_layer as R  # noqa: E402

RUN = dt.datetime(2026, 12, 26, 12, tzinfo=dt.timezone.utc)
UTC = dt.timezone.utc


class FakeRun:
    """Hourly rain that falls evenly between two hours of the run, in chosen cells."""
    run, label, res = RUN, "test", 0.1

    def __init__(self, lats, lons, falls):
        self.lats, self.lons, self.falls = np.asarray(lats), np.asarray(lons), falls

    def steps(self, field):
        return list(range(0, 91))

    def acc(self, field, step):
        a = np.zeros((len(self.lats), len(self.lons)), np.float32)
        for (i, j), mm, h0, h1 in self.falls:
            a[i, j] += mm * min(max((step - h0) / float(h1 - h0), 0), 1)
        return a


def outlook(points, days=2, **rec):
    base = dict({"cat": 1, "flood": 0, "hail": 0, "wind": 0, "tprob": 50}, **rec)
    dates = [(dt.date(2026, 12, 27) + dt.timedelta(days=i)).isoformat() for i in range(days)]
    return {"dates": dates, "points": [{"lat": a, "lon": b, "d": [dict(base) for _ in dates]} for a, b in points]}


class RainTotals(unittest.TestCase):
    def setUp(self):
        self._mask = R.land_mask
        R.land_mask = lambda lats, lons, month: np.ones((len(lats), len(lons)), bool)

    def tearDown(self):
        R.land_mask = self._mask

    def grid(self, lat, lon, half=1.0):
        n = int(round(half / 0.1))
        return lat + 0.1 * np.arange(n, -n - 1, -1), lon + 0.1 * np.arange(-n, n + 1)

    def coast(self, mm, cells=9, h0=20, h1=30):
        """Rain at Cooktown (15.46S 145.25E), with the outlook's real points either side of it."""
        lats, lons = self.grid(-15.46, 145.25)
        c = len(lats) // 2
        at = [(c + di, c + dj) for di in (-1, 0, 1) for dj in (-1, 0, 1)][:cells]
        return FakeRun(lats, lons, [(k, mm, h0, h1) for k in at])

    def test_rain_between_the_points_is_found(self):
        out = outlook([(-15.46, 144.70), (-16.18, 145.42)])
        run = self.coast(300)
        chance = {"2026-12-27": (np.array([60.0, 60.0]), np.array([20.0, 20.0]))}
        R.apply(out, run, chance)
        self.assertEqual(max(p["d"][0]["flood"] for p in out["points"]), 2)      # 250 mm+ is Moderate
        i, j = [int(np.argmin(abs(a - v))) for a, v in ((run.lats, -15.46), (run.lons, 144.70))]
        self.assertEqual(run.acc("tp", 48)[i, j], 0)                              # the point's own cell is dry

    def test_one_wet_cell_is_not_an_area(self):
        out = outlook([(-15.46, 144.70)])
        R.apply(out, self.coast(600, cells=1))
        self.assertEqual(out["points"][0]["d"][0]["flood"], 0)

    def test_one_run_the_ensemble_doubts_stops_at_slight(self):
        for chance, want in ((2.0, 1), (15.0, 3)):
            out = outlook([(-15.46, 144.70)])
            R.apply(out, self.coast(600), {"2026-12-27": (np.array([chance]), np.array([0.0]))})
            self.assertEqual(out["points"][0]["d"][0]["flood"], want)

    def test_no_ensemble_stops_at_moderate(self):
        out = outlook([(-15.46, 144.70)])
        R.apply(out, self.coast(600))
        self.assertEqual(out["points"][0]["d"][0]["flood"], 2)

    def test_chance_steps(self):
        t = R.chance_tier(np.array([14.0, 15.0, 40.0, 40.0, 100.0]), np.array([0.0, 0.0, 14.0, 15.0, 90.0]))
        self.assertEqual(t.tolist(), [0, 1, 1, 2, 2])

    def test_south_of_the_tropic_uses_40_per_cent(self):
        lats, lons = self.grid(-34.9, 150.46)
        c = len(lats) // 2
        run = FakeRun(lats, lons, [((c + i, c + j), 70, 20, 30) for i in (-1, 0, 1) for j in (-1, 0, 1)])
        out = outlook([(-34.90, 150.46)])
        R.apply(out, run)
        self.assertEqual(out["points"][0]["d"][0]["flood"], 1)

    def test_rain_either_side_of_10am_is_one_local_day(self):
        # 100 mm before and 100 mm after 10 am AEST on the 28th: 200 mm on the 28th, local time
        lats, lons = self.grid(-15.46, 145.25)
        c = len(lats) // 2
        ten = 36                                                                  # 28 Dec 00Z from 26/12Z
        cells = [(c + i, c + j) for i in (-1, 0, 1) for j in (-1, 0, 1)]
        run = FakeRun(lats, lons, [(k, 200, ten - 6, ten + 6) for k in cells])
        out = outlook([(-15.46, 144.70)])
        R.apply(out, run)
        self.assertEqual([d["flood"] for d in out["points"][0]["d"]], [0, 1])

    def test_never_lowers_a_tier(self):
        out = outlook([(-15.46, 144.70)], flood=3)
        R.apply(out, self.coast(200))
        self.assertEqual(out["points"][0]["d"][0]["flood"], 3)

    def test_survives_joshs_category(self):
        # a rainfall total is not a storm: it stays when he shows no storms there
        out = outlook([(-15.46, 144.70)], flood=0)
        R.apply(out, self.coast(300))
        rec = dict(out["points"][0]["d"][0], srain=1)
        self.assertEqual(M.harmonise(rec, 0)["flood"], 2)

    def test_each_day_gets_one_ensemble_block(self):
        steps = list(range(24, 361, 24))
        for run, want in ((dt.datetime(2026, 12, 26, 0, tzinfo=UTC), (48, 72)), (RUN, (24, 48))):
            self.assertEqual(R.ens_window(steps, run, dt.date(2026, 12, 28)), want)

    def test_layer_never_raises(self):
        self.assertEqual(R.main("/nonexistent/outlook.json"), 0)


if __name__ == "__main__":
    unittest.main(verbosity=1)
