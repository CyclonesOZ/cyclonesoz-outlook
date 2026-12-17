"""Tests for the fine hazard rules and drawn outlines (pipeline/fine_areas.py). Needs numpy, scipy,
contourpy (alert-scan.yml installs them)."""
import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fine_areas as F  # noqa: E402
import morning_email as M  # noqa: E402


def cell(**kw):
    base = {"mucape": 0.0, "shear6": 0.0, "scp": 0.0, "stp": 0.0, "ship": 0.0, "mucin": 0.0, "rain": 0.0, "t500": -10.0,
            "ship_peak": 0.0, "cape_at_ship": 0.0, "frzl": 4000.0, "dcape": 0.0, "dd700": 0.0, "lr03": 0.0, "dcp": 0.0}
    base.update(kw)
    return {k: np.array([v], float) for k, v in base.items()}


class RulesTest(unittest.TestCase):
    def test_category_follows_the_outlook(self):
        self.assertEqual(F.categorise(cell(mucape=2000, shear6=18, scp=7, rain=5))[0][0], 3)    # MDT on SCP
        self.assertEqual(F.categorise(cell(mucape=2000, shear6=18, scp=7, rain=0))[0][0], 0)    # no rain, no storms
        self.assertEqual(F.categorise(cell(mucape=2000, shear6=18, scp=7, rain=5, mucin=-120))[0][0], 2)  # capped

    def test_large_hail_is_not_capped_by_the_category(self):
        # Josh, 20 Nov: the outlook caps hail, but large and very large count when they emerge
        c = cell(ship_peak=3.2, cape_at_ship=2000, frzl=4000)
        self.assertEqual(F.hail_tier(c, np.array([2]))[0], 3)
        self.assertEqual(F.hail_tier(c, np.array([0]))[0], 0)                     # still needs storms
        self.assertEqual(F.hail_tier(cell(ship_peak=3.2, cape_at_ship=2000, frzl=5200), np.array([2]))[0], 2)  # melts

    def test_damaging_wind_is_taken_down_by_the_models_overstatement(self):
        # Thargomindah, 20 Nov 2026: the outlook called this destructive (DCP 2.1)
        c = cell(dcape=1112, dd700=12.3, shear6=18.7, mucape=2052, dcp=2.1)
        raw = F.wind_potential(c, np.array([3]))[0]
        self.assertGreaterEqual(raw, 125)
        self.assertEqual(F.tier_kmh(np.array([raw / 1.3]))[0], 1)                 # damaging, not destructive

    def test_heavy_rain_needs_rain_above_normal_and_moist_air(self):
        z = np.zeros(1)
        self.assertEqual(F.rain_tiers(np.array([70.0]), z, np.array([65.0]), np.array([55.0]), np.array([60.0]))[0], 2)
        self.assertEqual(F.rain_tiers(np.array([70.0]), z, np.array([45.0]), np.array([55.0]), np.array([60.0]))[0], 0)
        self.assertEqual(F.rain_tiers(np.array([15.0]), z, np.array([65.0]), np.array([40.0]), np.array([20.0]))[0], 0)
        self.assertEqual(F.rain_tiers(np.array([70.0]), z, np.array([80.0]), np.array([76.0]), np.array([300.0]))[0], 0)  # wet season normal

    def test_heavy_rain_storms_need_every_ingredient(self):
        # 16 Dec 2026 over Ipswich (ECMWF 15/12Z): 51 mm of moisture against a 58.6 mm line, CAPE ~1,800,
        # no lid, DCAPE ~580, RH700 ~76%, a few mm of model storm rain nearby. The storm and rain rules
        # both missed it; this one must not.
        lats, lons = np.array([-27.6, -27.7, -27.8]), np.array([152.7, 152.8, 152.9])
        shape = (3, 3)
        full = lambda v: np.full(shape, float(v))

        def day(**kw):
            r = {"rain": full(3), "crain": full(0), "sr_pw": full(51), "sr_cape": full(1800), "sr_cin": full(-5),
                 "sr_dcape": full(580), "sr_r700": full(76)}
            r.update({k: full(v) for k, v in kw.items()})
            return r

        thr, land = full(58.6), full(80)
        r = day(); r["crain"][0, 0] = 12.5          # storms in the model one cell away is enough
        self.assertTrue((F.storm_rain_tiers(r, thr, land, lats, 0.1) == 1).all())
        for bad in ({"sr_pw": 45}, {"sr_cape": 500}, {"sr_cin": -120}, {"sr_dcape": 1300}, {"sr_r700": 35}):
            r = day(crain=12.5, **bad)
            self.assertFalse(F.storm_rain_tiers(r, thr, land, lats, 0.1).any(), bad)
        self.assertFalse(F.storm_rain_tiers(day(crain=2), thr, land, lats, 0.1).any())     # no storms in the model
        self.assertFalse(F.storm_rain_tiers(day(crain=12.5), thr, full(np.nan), lats, 0.1).any())  # at sea
        self.assertFalse(F.storm_rain_tiers(day(crain=12.5), thr, land, lats + 10, 0.1).any())    # tropics (17-18 S)
        # tier 2: moister (90% of the line) and 20 mm+ of model storm rain nearby
        self.assertTrue((F.storm_rain_tiers(day(crain=24.5, sr_pw=54), thr, land, lats, 0.1) == 2).all())
        self.assertTrue((F.storm_rain_tiers(day(crain=24.5, sr_pw=51), thr, land, lats, 0.1) == 1).all())
        # a run without the fields (older frames) flags nothing rather than failing
        self.assertFalse(F.storm_rain_tiers({"rain": full(3)}, thr, land, lats, 0.1).any())

    def test_morning_rules_add_the_heavy_rain_storm_rules(self):
        th = F.morning_rules({"rules": [{"id": "storms_minor", "level": 1}, {"id": "rain_minor", "level": 1}]})
        ids = [r["id"] for r in th["rules"]]
        self.assertIn("flash_1", ids)
        self.assertIn("flash_2", ids)
        self.assertNotIn("rain_minor", ids)

    def test_climate_maps(self):
        cl = F.Climate()
        rain, pw = cl.on(np.array([-12.46]), np.array([130.84]), 11)              # Darwin, November
        self.assertTrue(90 < rain[0, 0] < 160 and 70 < pw[0, 0] < 82)
        rain, pw = cl.on(np.array([-37.81]), np.array([144.96]), 7)               # Melbourne, July
        self.assertTrue(30 < rain[0, 0] < 70 and 30 < pw[0, 0] < 42)


class OutlineTest(unittest.TestCase):
    def test_a_traced_ring_comes_out_smooth(self):
        t = np.linspace(0, 2 * np.pi, 400, endpoint=False)
        jag = np.column_stack([140 + 2 * np.cos(t) + 0.03 * np.sign(np.sin(40 * t)), -25 + 1.5 * np.sin(t)])
        r = F.smooth_ring(jag)
        self.assertTrue(F.RING_POINTS[0] <= len(r) <= F.RING_POINTS[1])
        turn = np.diff(np.unwrap(np.arctan2(*np.diff(np.vstack([r, r[:2]]), axis=0).T[::-1])))
        self.assertLess(np.abs(turn).max(), 0.5)                                  # no sharp corners left
        back = F.unpack_rings(F.pack_rings([r]))[0]
        self.assertLess(np.abs(back - np.round(r, 2)).max(), 0.011)

    def test_metros(self):
        self.assertEqual(F.near_metro(-33.87, 151.0), "Sydney")
        self.assertIsNone(F.near_metro(-25.42, 142.65))                           # Windorah

    def test_specks_merge_into_a_neighbour_or_hide_unless_on_a_metro(self):
        def item(pts, fam="storms", level=1):
            return {"fam": fam, "level": level, "pts": pts, "events": [], "dates": ["2026-11-20"], "rules": [],
                    "first_seen": "9", "n_pc": 0}
        big = item([(-30.0, 146.0), (-30.72, 146.0), (-30.0, 146.72), (-30.72, 146.72)])
        near = item([(-30.0, 148.0)])                                            # 1.3 deg away: merged
        far = item([(-20.0, 130.0)])                                             # hidden
        sydney = item([(-33.86, 151.2)])                                         # kept
        run = {"points": [{"lat": -30.0, "lon": 146.0}, {"lat": -30.72, "lon": 146.0}]}
        kept, hidden = M.settle_tiny([big, near, far, sydney], None, run)
        self.assertEqual(hidden, 1)
        self.assertEqual(len(kept), 2)
        self.assertIn((-30.0, 148.0), kept[0]["pts"])
        self.assertIs(kept[1], sydney)


class FetchTest(unittest.TestCase):
    """fine_grid._get against a local server: a stalled read is retried, and a read that fails every
    try names the file (20 and 23 Nov 2026: one stuck frame skipped the whole fine grid, unnamed)."""

    def setUp(self):
        import http.server
        import threading
        import fine_grid as G
        self.G, self.hits = G, {}
        hits = self.hits

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                n = hits[self.path] = hits.get(self.path, 0) + 1
                if self.path == "/missing.png":
                    self.send_error(404)
                    return
                if self.path == "/stuck.png" or (self.path == "/once.png" and n == 1):
                    threading.Event().wait(1.0)   # longer than the test's timeout
                    return
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.backoff, G.BACKOFF = G.BACKOFF, (0, 0)

    def tearDown(self):
        self.G.BACKOFF = self.backoff
        self.srv.shutdown()

    def test_a_stalled_read_is_tried_again(self):
        self.assertEqual(self.G._get(self.base + "/once.png", timeout=0.3), b"ok")
        self.assertEqual(self.hits["/once.png"], 2)

    def test_a_read_that_never_answers_names_the_file(self):
        with self.assertRaises(self.G.FetchError) as cm:
            self.G._get(self.base + "/stuck.png", timeout=0.3)
        self.assertEqual(self.hits["/stuck.png"], 3)
        self.assertIn("/stuck.png", str(cm.exception))
        self.assertIn("3 tries", str(cm.exception))

    def test_a_404_is_not_tried_again(self):
        with self.assertRaises(self.G.FetchError) as cm:
            self.G._get(self.base + "/missing.png", timeout=0.3)
        self.assertEqual(self.hits["/missing.png"], 1)
        self.assertIn("HTTPError", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
