"""Tests for the morning 3-day severe email (pipeline/morning_email.py). Stdlib only."""
import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import alert_scan  # noqa: E402
import morning_email as M  # noqa: E402

try:
    import fine_areas as F  # needs numpy, scipy, contourpy (installed in alert-scan.yml)
    HAVE_NUMPY = True
except ImportError:
    F, HAVE_NUMPY = None, False

TH = {"rules": [
    {"id": "storms_minor", "level": 1, "label": "Severe storms (MDT)"},
    {"id": "wind_mod", "level": 2, "label": "Destructive winds (125+ km/h)"},
    {"id": "rain3_minor", "level": 1, "label": "Persistent rain (3-day region bar)"},
    {"id": "gust_minor", "level": 1, "label": "Damaging wind gusts (90+ km/h)"},
]}
DATES = ["2026-11-19", "2026-11-20", "2026-11-21", "2026-11-22"]


def rec(**kw):
    base = {"cape": 0, "shear": 0, "scp": 0, "ship": 0, "dcape": 0, "rain": 0, "hail": 0, "wind": 0, "cat": 0, "stp": 0}
    base.update(kw)
    return base


def event(date, pts, rules, first_seen=None):
    return {"date": date, "lead": DATES.index(date) + 1, "points": ["%.2f,%.2f" % p for p in pts], "rules": rules,
            "districts": ["Test District"], "first_seen": first_seen}


def run_with(points):
    return {"run_date": "2026-11-18T20:00:00Z", "model": "ecmwf_ifs025", "dates": DATES,
            "points": [{"lat": lat, "lon": lon, "d": d} for (lat, lon), d in points.items()]}


class Districts:
    features = []


REAL_DISTRICTS = alert_scan.Districts(alert_scan.DISTRICTS)


class MorningEmailTest(unittest.TestCase):
    def test_same_area_over_three_days_is_one_item(self):
        evs = [event(d, [(-30.0, 146.0), (-30.7, 146.0)], ["rain3_minor"]) for d in DATES[:3]]
        items = M.build_items(evs, TH)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["dates"], DATES[:3])
        self.assertEqual(items[0]["level"], 1)

    def test_storms_are_one_item_per_day(self):
        # Josh, 17 Dec 2026: "can we do storm risk day by day from now on?"
        evs = [event(d, [(-30.0, 146.0), (-30.7, 146.0)], ["storms_minor", "wind_mod"]) for d in DATES[:3]]
        items = M.build_items(evs, TH)
        self.assertEqual(len(items), 3)
        self.assertEqual(sorted(it["dates"][0] for it in items), DATES[:3])
        for it in items:
            self.assertEqual((it["fam"], len(it["dates"]), it["level"]), ("storms", 1, 2))

    def test_very_dangerous_comes_from_the_published_high_not_the_model_wind_tier(self):
        # The model puts wind tier 2 on both points; Josh's published map has HIGH on one only.
        pts = [(-30.0, 146.0), (-30.7, 146.0)]
        ev = event(DATES[0], pts, ["storms_minor", "wind_mod"])
        ev["published_high"] = ["-30.00,146.00"]
        items = M.build_items([ev], TH)
        self.assertTrue(items[0]["pub_known"])
        self.assertEqual(items[0]["pub_high"], ["-30.00,146.00"])
        # with no published map for the day the item says so, and the model's tiers stand in
        self.assertFalse(M.build_items([event(DATES[0], pts, ["storms_minor"])], TH)[0]["pub_known"])

    def test_day_four_is_left_out(self):
        self.assertEqual(M.build_items([event(DATES[3], [(-30.0, 146.0)], ["storms_minor"])], TH), [])

    def test_far_apart_clusters_do_not_chain_into_one_area(self):
        # Clusters 1.4 degrees apart in a line, on alternating days: plain linkage made one item
        # 11 degrees long out of these. The span cap must stop it.
        evs = [event(DATES[i % 3], [(-15.0 - 1.4 * i, 134.0)], ["storms_minor"]) for i in range(9)]
        items = M.build_items(evs, TH)
        self.assertGreater(len(items), 1)
        for it in items:
            lats = [p[0] for p in it["pts"]]
            self.assertLessEqual(max(lats) - min(lats), M.MAX_SPAN_DEG)

    # ---- one very wide area (SWPA123, 27 Dec 2026) ----
    FIRE = {"rules": [{"id": "fire_minor", "level": 1, "min_points": 6, "label": "Severe fire danger (FFDI 50+)"},
                      {"id": "fire_mod", "level": 2, "min_points": 1, "label": "Extreme fire danger (FFDI 100+)"},
                      {"id": "fire_sig", "level": 3, "min_points": 6, "label": "Widespread extreme fire danger"}]}

    def wide_fire(self):
        """An unbroken fire area from the Goldfields to western NSW, extreme only in WA but for one SA point."""
        pts = [(-30.0 - 0.72 * j, 120.0 + 0.72 * i) for i in range(32) for j in range(4)]
        ext = [p for p in pts if p[1] < 126] + [(-32.16, 138.0)]
        ks = lambda ps: ["%.2f,%.2f" % p for p in ps]
        ev = event(DATES[1], pts, ["fire_sig", "fire_mod", "fire_minor"])
        ev["rule_points"] = {"fire_sig": ks(ext), "fire_mod": ks(ext), "fire_minor": ks(pts)}
        return ev, pts

    def test_a_very_wide_area_is_one_item_per_state(self):
        places = M.Places(REAL_DISTRICTS)
        ev, pts = self.wide_fire()
        items = M.build_items([ev], self.FIRE, places)
        by = {places.state(*it["pts"][len(it["pts"]) // 2]): it for it in items}
        self.assertEqual(sorted(by), ["NSW", "SA", "WA"])
        self.assertEqual(sorted(p for it in items for p in it["pts"]), sorted(pts))  # no point lost, none twice
        # each part's own tier, not the whole's
        self.assertEqual({k: it["level"] for k, it in by.items()}, {"WA": 3, "SA": 2, "NSW": 1})
        run = run_with({p: [rec(fire=4, ffdi=104, ft=43, frh=8, fwk=41)] * 4 for p in pts})
        labels = {r["id"]: r["label"] for r in self.FIRE["rules"]}
        head, *_, notes = M.describe(by["SA"], run, places, labels)
        self.assertNotIn("WA", head + notes)
        self.assertIn("SA", head)

    def test_a_cyclone_or_a_normal_sized_area_is_never_split(self):
        places = M.Places(REAL_DISTRICTS)
        ev, _ = self.wide_fire()
        tc = dict(ev, rules=["tc_minor"], rule_points={"tc_minor": ev["points"]})
        self.assertEqual(M.split_wide(tc, "tc", self.FIRE, places), [tc])
        near = event(DATES[1], [(-33.0, 140.0 + 0.72 * i) for i in range(8)], ["fire_minor"])   # SA into NSW, 5 degrees
        near["rule_points"] = {"fire_minor": near["points"]}
        self.assertEqual(M.split_wide(near, "fire", self.FIRE, places), [near])

    def test_an_area_is_named_for_its_postcodes_not_its_empty_country(self):
        places = M.Places(REAL_DISTRICTS)
        outback = [(-28.0 - 0.72 * j, 129.5 + 0.72 * i) for i in range(10) for j in range(4)]   # north-west SA: few postcodes
        mid_north = [(-33.1, 138.2), (-33.8, 138.2), (-33.8, 138.9)]
        self.assertTrue(places.area_name(outback + mid_north).startswith("the SA Mid North"))

    @unittest.skipUnless(HAVE_NUMPY, "numpy, scipy and contourpy not installed")
    def test_the_parts_of_a_wide_area_do_not_overlap(self):
        places = M.Places(REAL_DISTRICTS)
        ev, pts = self.wide_fire()
        run = run_with({p: [rec(fire=4, ffdi=104)] * 4 for p in pts})
        rings = [F.unpack_rings(M.shape_item(it, run)["outer"]) for it in M.build_items([ev], self.FIRE, places)]
        grid = [(120 + 0.1 * i, -31.0) for i in range(230)]
        inside = [sum(any(F._inside(q, r) for r in rs) for rs in rings) for q in grid]
        self.assertLessEqual(sum(n > 1 for n in inside), 4)      # a smoothed corner at most
        self.assertLessEqual(sum(n == 0 for n in inside), 4)     # and no gap between them

    def test_fire_numbers_come_from_the_model_or_are_left_out(self):
        pds = [(-33.0, 138.0 + i, 0, {"ft": 40 + i, "frh": 6 + i, "fwk": 31 + 2 * i}) for i in range(6)]
        self.assertEqual(M.fire_numbers(pds), "At the worst time of day: 40 to 44 C, humidity 6 to 10%, winds 30 to 40 km/h.")
        self.assertEqual(M.fire_numbers([(0, 0, 0, {"ft": 41, "frh": None, "fwk": 30})]), "")   # humidity missing: say nothing
        self.assertEqual(M.fire_numbers([(0, 0, 0, {"ffdi": 104})]), "")                        # an older run
        self.assertEqual(M.fire_numbers([]), "")

    def test_storms_and_rain_in_one_cluster_give_two_items(self):
        items = M.build_items([event(DATES[0], [(-36.4, 146.7)] * 1, ["storms_minor", "rain3_minor"])], TH)
        self.assertEqual(sorted(it["fam"] for it in items), ["rain", "storms"])

    def test_higher_tier_ranks_first(self):
        evs = [event(DATES[0], [(-36.0, 147.0), (-36.5, 147.0), (-36.0, 147.5)], ["rain3_minor"]),
               event(DATES[1], [(-20.0, 139.0)], ["wind_mod"])]
        items = M.build_items(evs, TH)
        self.assertEqual(items[0]["fam"], "storms")

    def test_one_spot_one_day_minor_is_a_smaller_signal(self):
        it = M.build_items([event(DATES[0], [(-20.0, 139.0)], ["storms_minor"])], TH)[0]
        self.assertFalse(M.is_main(it))

    def test_compose_reads_like_the_brief(self):
        pts = [(-30.0, 146.0), (-30.7, 146.0), (-30.0, 146.7)]
        run = run_with({p: [rec(cape=2500, shear=40, wind=2, cat=3, rain=12, dcape=900, scp=3)] * 4 for p in pts})
        subject, body = M.compose(run, TH, [event(DATES[1], pts, ["storms_minor", "wind_mod"])], REAL_DISTRICTS, ["test data"])
        self.assertIn("Severe storms possible in western NSW", subject)
        self.assertIn("\n1. Severe storms possible in western NSW\n", body)
        self.assertIn("Writer: Severe thunderstorms · Moderate.", body)
        # no model frames here, so the usual storm hours, in western NSW's own time (Josh, 17 Dec)
        self.assertIn("   Fri 20 Nov 1 pm to 11 pm AEDT · Moderate", body)
        notes = body.split("Notes: ")[1].split("\n")[0]
        self.assertIn("destructive wind gusts of 125 km/h or more", notes)
        for jargon in ("SCP", "DCAPE", "SHIP", "STP"):  # the writer would copy these into member text
            self.assertNotIn(jargon, notes)
        item = body.split("\n1. ")[1].split("\n\n")[0]
        self.assertEqual(len(item.split("\n")), 6)  # Josh: the first email was "way too long"

    def test_email_reads_day_by_day_and_the_subject_names_the_biggest(self):
        nsw = [(-30.0, 146.0), (-30.7, 146.0), (-30.0, 146.7)]
        qld = [(-20.0, 139.0), (-20.7, 139.0), (-20.0, 139.7)]
        run = run_with({p: [rec(cape=2500, shear=40, wind=2, cat=3, rain=12)] * 4 for p in nsw + qld})
        evs = [event(DATES[0], qld, ["storms_minor"]), event(DATES[2], nsw, ["storms_minor", "wind_mod"])]
        subject, body = M.compose(run, TH, evs, REAL_DISTRICTS, [])
        self.assertRegex(subject, r"^3-day severe watch: Severe storms possible in western NSW, Saturday \(\+1 more\)$")
        thu, sat = body.index("\nTHURSDAY 19 NOVEMBER\n"), body.index("\nSATURDAY 21 NOVEMBER\n")
        self.assertLess(thu, sat)                                   # days in order...
        self.assertLess(thu, body.index("1. Severe storms possible in north-west QLD"))
        self.assertLess(sat, body.index("2. Severe storms possible in western NSW"))  # ...numbered in that order
        self.assertNotIn("FRIDAY", body)                            # no heading for a day with nothing
        self.assertIn('color:#2b5f8e">SATURDAY 21 NOVEMBER</div>', M.to_html(body))

    def test_valid_times_are_local_and_useful(self):
        # Josh, 17 Dec 2026: "right now it's just 8 a.m. to 8 a.m. and it'd be better if it was actually useful"
        places = M.Places(REAL_DISTRICTS)
        item = lambda fam, pts, dates: {"fam": fam, "pts": pts, "dates": dates}
        perth, bris = [(-31.9, 115.9)], [(-27.5, 153.0)]
        v = M.valid_window(item("storms", bris, ["2026-12-18"]), None, places)
        self.assertEqual(M.valid_text(v), "Fri 18 Dec 1 pm to 11 pm AEST")         # Queensland: no daylight saving
        v = M.valid_window(item("frost", perth, ["2026-07-10"]), None, places)
        self.assertEqual(M.valid_text(v), "Fri 10 Jul 9 pm to Sat 11 Jul 9 am AWST")  # the night into the frosty morning
        v = M.valid_window(item("fire", perth, ["2026-12-18", "2026-12-19"]), None, places)
        self.assertEqual(M.valid_text(v), "Fri 18 Dec 9 am to Sat 19 Dec 9 pm AWST")
        v = M.valid_window(item("heat", perth, ["2026-12-20"]), None, places)   # whole days, not "midnight to midnight"
        self.assertEqual(M.valid_text(v), "Sun 20 Dec, all day AWST")
        v = M.valid_window(item("heat", bris, ["2026-12-20", "2026-12-21"]), None, places)
        self.assertEqual(M.valid_text(v), "Sun 20 Dec to Mon 21 Dec, all day AEST")
        v = M.valid_window(item("tc", perth, ["2026-12-18"]), None, places)     # cyclones keep the model day
        self.assertEqual((v["from"].isoformat(), v["until"].isoformat()), ("2026-12-18T00:00:00+00:00", "2026-12-19T00:00:00+00:00"))

    @unittest.skipUnless(HAVE_NUMPY, "the model timing needs numpy")
    def test_model_timing_follows_the_storms(self):
        import numpy as np
        import fine_areas as F

        class Run:   # convective rain over the cells from 05Z to 09Z only, hourly steps
            run = dt.datetime(2026, 12, 17, 12, tzinfo=dt.timezone.utc)
            def has(self, f): return True
            def day_steps(self, f, day): return list(range(13, 37)), 12          # 18 Dec 00Z to 24Z
            def acc(self, f, s): return np.full((4, 4), sum(3.0 for h in range(13, s + 1) if 17 < h <= 21))
            def frame(self, f, s): return self.acc(f, s)

        class Fine:
            run, gust_k = Run(), 1.3
            def ij(self, la, lo): return (0, 0) if la > -27.4 else (1, 1)
        it = {"fam": "storms", "pts": [(-27.5, 153.0)], "dates": ["2026-12-18"],
              "support": {"cells": [(-27.3, 153.0)] * 3 + [(-27.5, 153.0)] * 3}}
        a, b = F.active_window(it, Fine())
        self.assertEqual((a.isoformat(), b.isoformat()), ("2026-12-18T05:00:00+00:00", "2026-12-18T12:00:00+00:00"))  # +3 h
        v = M.valid_window(it, Fine(), M.Places(REAL_DISTRICTS))
        self.assertEqual(M.valid_text(v), "Fri 18 Dec 3 pm to 10 pm AEST")   # 4 model hours, plus 3

    def test_heavy_rain_storms_are_storm_items_with_rain_first(self):
        # Josh, 17 Dec: a storm over Ipswich "produced intense rainfall and actually went very dangerous"
        th = {"rules": TH["rules"] + [{"id": "flash_1", "level": 1, "label": "Severe storms with heavy rain"},
                                      {"id": "flash_2", "level": 2, "label": "Severe storms with intense rain"}]}
        pts = [(-27.6, 152.8), (-28.3, 152.8)]
        run = run_with({p: [rec(cape=1800, shear=15, cat=2, rain=4, pw=52, pw_thr=58.6, flash=2)] * 4 for p in pts})
        items = M.build_items([event(DATES[0], pts, ["flash_2", "flash_1"])], th)
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0]["fam"], items[0]["flash"], items[0]["level"]), ("storms", 2, 2))
        subject, body = M.compose(run, th, [event(DATES[0], pts, ["flash_2", "flash_1"])], REAL_DISTRICTS, ["test data"])
        item = body.split("\n1. ")[1].split("\n\n")[0]
        self.assertIn("Severe storms with heavy rain possible in", item.split("\n")[0])
        self.assertIn("Intense rainfall, dangerous flash flooding.", item)
        self.assertIn("precipitable water 52 mm (heavy-rain line 59)", item)
        self.assertIn("Inner: around", item)                       # tier 2 draws the very dangerous ring
        notes = item.split("Notes: ")[1]
        self.assertIn("Main threat: intense rainfall that may lead to dangerous flash flooding", notes)
        self.assertNotIn("Rain is secondary", notes)
        self.assertEqual(len(item.split("\n")), 6)
        # the model's wind tier is not said when only the heavy-rain rule fired
        pts3 = pts + [(-28.0, 152.3)]  # a Minor on one day needs three points to be listed, not just mapped
        run = run_with({p: [rec(cape=1800, shear=15, cat=2, wind=1, rain=4, pw=52, pw_thr=58.6, flash=1)] * 4 for p in pts3})
        subject, body = M.compose(run, th, [event(DATES[0], pts3, ["flash_1"])], REAL_DISTRICTS, [])
        self.assertIn("Heavy rainfall, flash flooding.", body)
        self.assertNotIn("Damaging winds", body.split("\n1. ")[1].split("\n\n")[0])
        # with wind as well, a tier-1 rain threat comes second and the headline stays plain storms
        run = run_with({p: [rec(cape=2500, shear=40, wind=2, cat=3, rain=12, pw=52, pw_thr=58.6, flash=1)] * 4 for p in pts})
        subject, body = M.compose(run, th, [event(DATES[0], pts, ["storms_minor", "wind_mod", "flash_1"])], REAL_DISTRICTS, [])
        item = body.split("\n1. ")[1].split("\n\n")[0]
        self.assertIn("Severe storms possible in", item.split("\n")[0])
        self.assertIn("Destructive winds 125+ km/h, heavy rainfall, flash flooding.", item)
        self.assertIn("Also possible: heavy rainfall that may lead to flash flooding.", item)

    @staticmethod
    def _unpack(link, marker):
        import base64, json, zlib
        b64 = link.split(marker)[1]
        return json.loads(zlib.decompress(base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)), -15))

    @unittest.skipUnless(HAVE_NUMPY, "outlines need numpy, scipy and contourpy")
    def test_map_link_carries_drawn_outlines_after_the_hash(self):
        pts = [(-30.0, 146.0), (-30.72, 146.0), (-30.0, 146.72)]  # three points: one or two would be a speck
        run = run_with({p: [rec(cape=2500, shear=40, wind=2, cat=3)] * 4 for p in pts})
        run["points"].append({"lat": -29.28, "lon": 146.0, "d": []})
        subject, body = M.compose(run, TH, [event(DATES[0], pts[:1], ["wind_mod"]), event(DATES[2], pts, ["wind_mod"])],
                                  REAL_DISTRICTS, [])
        link = body.split("Map: ")[1].split("\n")[0]
        self.assertTrue(link.startswith("https://cyclonesoz.com.au/hq/severe-watch#2."))
        mac = body.split("Mac map: ")[1].split("\n")[0]
        self.assertEqual(mac, "http://localhost:8419/" + link[link.index("#"):])  # same areas on both links
        data = self._unpack(link, "#2.")
        self.assertEqual(data["days"], ["Thu 19", "Fri 20", "Sat 21"])
        n, fam, level, head, when, bits, outer, inner, seed = data["i"][0]
        # day 3 only: the one-point day 1 storm speck no longer joins it (storms are day by day) and is hidden
        self.assertEqual((n, fam, level, head, bits), (1, "storms", 2, "Severe storms possible in western NSW", 0b100))
        ring = F.unpack_rings(outer)[0]
        self.assertTrue(24 <= len(ring) <= 64)  # smooth, about as many points as Josh's own outlines
        for lat, lon in pts:  # the outlook's boxes sit inside the outline, with a margin
            self.assertTrue(F._inside((lon, lat), ring))
        self.assertFalse(F._inside((146.0, -32.5), ring))
        self.assertEqual(seed["key"], "scan:2026-11-18T20:00:00Z:1")
        page = M.to_html(body)
        self.assertIn('<a href="https://cyclonesoz.com.au/hq/severe-watch#2.', page)
        self.assertIn('<a href="http://localhost:8419/#2.', page)

    def test_mac_refresh_still_finds_the_map_link(self):
        # severemap/refresh.py takes the areas for the Mac's map (and its /hq upload) out of the
        # printed email by matching the Mac link. If the Map line changes, this must still match.
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "severemap", "refresh.py")
        spec = importlib.util.spec_from_file_location("severemap_refresh", path)
        refresh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(refresh)
        pts = [(-30.0, 146.0), (-30.72, 146.0), (-30.0, 146.72)]
        run = run_with({p: [rec(cape=2500, shear=40, wind=2, cat=3)] * 4 for p in pts})
        subject, body = M.compose(run, TH, [event(DATES[1], pts, ["storms_minor", "wind_mod"])], REAL_DISTRICTS, [])
        m = refresh.LINK.search(body)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), body.split("Map: ")[1].split("\n")[0].split("severe-watch", 1)[1])

    @unittest.skipUnless(HAVE_NUMPY, "outlines need numpy, scipy and contourpy")
    def test_post_alert_link_carries_a_drawn_draft(self):
        pts = [(-30.0, 146.0), (-30.72, 146.0), (-30.0, 146.72)]
        run = run_with({p: [rec(cape=2500, shear=40, wind=2 if p == pts[0] else 1, cat=3)] * 4 for p in pts})
        subject, body = M.compose(run, TH, [event(DATES[1], pts, ["storms_minor", "wind_mod"])], REAL_DISTRICTS, [])
        link = body.split("Post Alert: ")[1].split("\n")[0]
        self.assertTrue(link.startswith("https://cyclonesoz.com.au/post-alert#seed=1."))
        s = self._unpack(link, "#seed=1.")
        self.assertEqual((s["v"], s["type"], s["hazard"], s["tier"]), (2, "thunderstorm", "severe_thunderstorms", "moderate"))
        self.assertEqual(s["title"], "Severe storms possible in western NSW")
        self.assertEqual((s["from"], s["until"]), ("2026-11-20T02:00:00Z", "2026-11-20T12:00:00Z"))  # Fri 1 pm to 11 pm AEDT
        self.assertIn("destructive wind gusts", s["notes"])
        outer, inner = F.unpack_rings(s["outer"]), F.unpack_rings(s["inner"])
        self.assertEqual((len(outer), len(inner)), (1, 1))
        self.assertTrue(F._inside((146.0, -30.0), inner[0]))  # inner: the 125+ km/h point only
        self.assertFalse(F._inside((146.0, -30.72), inner[0]))
        self.assertIn(">Add to Post Alert drafts</a>", M.to_html(body))

    def test_without_numpy_the_links_fall_back_to_boxes(self):
        saved = sys.modules.get("fine_areas")
        sys.modules["fine_areas"] = None  # import fails, as on a runner without numpy
        try:
            pts = [(-30.0, 146.0), (-30.72, 146.0), (-30.0, 146.72)]
            run = run_with({p: [rec(cape=2500, shear=40, wind=2 if p == pts[0] else 1, cat=3)] * 4 for p in pts})
            subject, body = M.compose(run, TH, [event(DATES[1], pts, ["storms_minor", "wind_mod"])], REAL_DISTRICTS, [])
            s = self._unpack(body.split("Post Alert: ")[1].split("\n")[0], "#seed=1.")
            self.assertEqual(s["v"], 1)
            self.assertEqual(sorted(s["cells"]), [[-30.72, 146.0, 0], [-30.0, 146.0, 1], [-30.0, 146.72, 0]])
            self.assertTrue(body.split("Map: ")[1].startswith("https://cyclonesoz.com.au/hq/severe-watch#1."))
            self.assertTrue(body.split("Mac map: ")[1].startswith("http://localhost:8419/#1."))
            self.assertIn("outlines SKIPPED", body)
        finally:
            if saved is None:
                del sys.modules["fine_areas"]
            else:
                sys.modules["fine_areas"] = saved

    def test_nothing_found_still_sends_a_short_email(self):
        subject, body = M.compose(run_with({}), TH, [], Districts(), [])
        self.assertEqual(subject, "3-day severe watch: nothing at SWPA level")
        self.assertIn("Nothing in the next 3 days reaches an SWPA threshold.", body)

    def test_areas_are_named_by_district(self):
        pl = M.Places(REAL_DISTRICTS)
        self.assertEqual(pl.area_name([(-31.5, 145.0)]), "western NSW")  # near Cobar: Josh's own example
        self.assertEqual(pl.area_name([(-36.4, 146.7)]), "north-east VIC")  # Beechworth
        self.assertEqual(pl.area_name([(-12.5, 131.0)]), "the Top End")
        self.assertEqual(pl.area_name([(-16.9, 145.6)]), "Far North QLD")  # Cairns, which the compass got wrong
        self.assertEqual(pl.area_name([(-27.9, 141.5), (-27.9, 141.5), (-28.8, 139.5), (-28.8, 139.5)]),
                         "the Channel Country and north-east SA")

    def test_offshore_points_fall_back_to_a_compass(self):
        pl = M.Places(REAL_DISTRICTS)
        self.assertTrue(pl.area_name([(-12.0, 124.0)]).endswith("WA"))  # Timor Sea, north of the Kimberley

    def test_daily_key_is_the_perth_date(self):
        at = dt.datetime(2026, 11, 19, 20, 5, tzinfo=dt.timezone.utc)  # 4:05 am Fri in Perth
        self.assertEqual(M.daily_key(at), "morning-severe/2026-11-20")

    def test_no_key_means_no_send_and_no_error(self):
        old = os.environ.pop("RESEND_API_KEY", None)
        try:
            self.assertIn("RESEND_API_KEY is not set", M.send("s", "b", "k"))
        finally:
            if old is not None:
                os.environ["RESEND_API_KEY"] = old


if __name__ == "__main__":
    unittest.main()
