#!/usr/bin/env python3
"""Rainfall totals on the public outlook's Excessive Rainfall layer, from every cell of our ECMWF grid.

Josh, 27 Dec 2026, on Tropical Low 04U: "it's only showing for Monday, tomorrow, a slight risk of
excessive rainfall through central Queensland, when it should actually be showing a moderate risk or
even a high risk up in through far northern Queensland, where the tropical cyclone's get across the
coast."

Why it missed. build_outlook.R's flood_cat() reads the rain of ONE 25 km model cell at each outlook
point, and the points are 0.72 deg (~80 km) apart with none offshore. The point that would cover
Cooktown (15.46S 145.42E) is in the sea, so it was never on the grid: the nearest is 59 km inland. On
the run that built that morning's map the model had 472 mm in a day over the coast there, and the
points either side of it read 21 and 46 mm. The storm-rain layer (storm_rain_layer.py) is south of
the Tropic only, so nothing else could light up the north.

What this does, for days 1-4 (the days the map shows hazards for). Every cell of our own ECMWF grids
(fine_grid.py) on land, or within NEAR_LAND of it, counts for the outlook points within REACH of it, so
no rain falls between the points or off a stretch of coast. A point "reaches" a total when at least
MIN_AREA_KM2 of its cells do. The totals are flood_cat()'s own: 150 / 250 / 500 mm north of the
Tropic, 40% of that (60 / 100 / 200 mm) south of it. Two things are read from them:

  * the 50-member ensemble, by the chance of reaching the totals around the point. 15% for the Slight
    total is Slight and 40% is Moderate, the US Weather Prediction Center's own Excessive Rainfall
    steps; Moderate also needs a 15% chance of the Moderate total, because our Slight total is not a
    flash-flood guidance value (on the NSW low of 25 Dec 2026, 40% alone put Moderate over places radar
    had at 14 mm). The ensemble never makes High. One run of one model moves a cyclone's rain 100 km
    between updates; the ensemble had this coast marked on every run from 24 Dec;
  * the newest single run (9 km when there is one), by the total itself, as flood_cat() does. The
    wetter of the map's own 00Z-00Z day (10 am to 10 am AEST) and the local calendar day counts, so
    rain either side of 10 am is not cut in half across two maps. On its own it can only make Slight;
    Moderate and High need the ensemble to give the Slight total at least a 15% chance as well. (If
    the ensemble files are missing altogether, it can make Moderate but never High.)

It only ever raises a tier. Runs before storm_rain_layer.py, so a tier set here is the rainfall-total
tier that layer (and manual_compose.harmonise, on the days Josh publishes) builds on. The 3-hourly
frames get the day's tier in the windows it is raining in, because the viewer opens on those.

Each point-day it reaches carries "rmax" (mm, the single run) and "rchance" (%, the ensemble's chance
of the Slight total). It never fails the build: without the model grids it says why and leaves the
files as they were. Writes are atomic.

    python3 pipeline/rain_total_layer.py [docs/outlook.json [docs/archive/frames]]
"""
import concurrent.futures as cf
import datetime as dt
import gzip
import json
import math
import os
import sys

DAYS = 4                              # the viewer shows Category only from day 5
TROPIC = -23.5                        # as flood_cat(): nz(lat) > -23.5 is the tropical north
TIERS_MM = (150.0, 250.0, 500.0)      # flood_cat()'s daily totals, north of the Tropic
SOUTH = 0.4                           # and its share of them south of it
MIN_AREA_KM2 = 300.0                  # ~3 cells of the 9 km grid, 1 of the 25 km grid
NEAR_LAND = 0.25                      # deg of sea counted: one 25 km cell of model position error
REACH = 0.65                          # deg (~70 km): how far a point speaks for; the points are 0.72 apart
CHANCE = (15.0, 40.0)                 # % of members reaching the Slight total: Slight, Moderate
CHANCE_MOD = 15.0                     # and for Moderate, % reaching the Moderate total too
FRAME_MM = 10.0                       # rain in a 3-hour window for the frame to carry the day's tier


def local_offset(lon):
    """Standard-time hours ahead of UTC, to the hour: WA 8, NT and SA 9 (9.5), the east 10."""
    return 8 if lon < 129 else (9 if lon < 141 else 10)


def acc_at(mrun, hour):
    """Rain (mm) since the run started at any hour, between its steps in a straight line; 0 before it
    starts, None past its end."""
    import numpy as np
    if hour <= 0:
        return np.zeros((len(mrun.lats), len(mrun.lons)), np.float32)
    steps = [s for s in mrun.steps("tp") if s > 0]
    if hour > steps[-1]:
        return None
    hi = min(s for s in steps if s >= hour)
    if hi == hour:
        return mrun.acc("tp", hi)
    lo = max([0] + [s for s in steps if s < hour])
    w = (hour - lo) / float(hi - lo)
    return mrun.acc("tp", lo) * (1 - w) + mrun.acc("tp", hi) * w


def window(mrun, start, hours):
    """Rain (mm) over [start, start + hours) on the run's own grid, or None when it isn't covered."""
    import numpy as np
    h0 = (start - mrun.run).total_seconds() / 3600.0
    if h0 + hours <= 0:
        return None
    a, b = acc_at(mrun, h0), acc_at(mrun, h0 + hours)
    return None if b is None else np.maximum(b - a, 0)


def day_rain(mrun, day):
    """Per cell, the wetter of the map's 00Z day and the local calendar day; None if not covered."""
    import numpy as np
    t0 = dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc)
    best = window(mrun, t0, 24)
    if best is None:
        return None
    off = np.array([local_offset(x) for x in mrun.lons])
    for h in sorted(set(off.tolist())):
        w = window(mrun, t0 - dt.timedelta(hours=h), 24)
        if w is not None:
            best = np.where(off[None, :] == h, np.maximum(best, w), best)
    return np.nan_to_num(best, nan=0.0)


def land_mask(lats, lons, month):
    """True on land and within NEAR_LAND of it (the climatology's rain normals exist only on land)."""
    import numpy as np
    from scipy import ndimage
    import fine_areas
    land = np.isfinite(fine_areas.Climate().on(lats, lons, month)[0])
    res = abs(float(lats[1] - lats[0]))
    return ndimage.distance_transform_edt(~land, sampling=(res, res)) <= NEAR_LAND + 1e-6


def owners(points, lats, lons, mask):
    """(point index, row, col) for every counted cell within REACH of a point. A cell between two
    points counts for both, as a place 50 km from each of them would expect."""
    import numpy as np
    from scipy.spatial import cKDTree
    who, I, J = [], [], []
    ci, cj = np.nonzero(mask)
    for lat in sorted({p["lat"] for p in points}):      # longitude shrinks with latitude: one row at a time
        k = math.cos(math.radians(lat))
        near = np.abs(lats[ci] - lat) <= REACH
        if not near.any():
            continue
        a, b = ci[near], cj[near]
        tree = cKDTree(np.column_stack([lats[a], lons[b] * k]))
        idx = [i for i, p in enumerate(points) if p["lat"] == lat]
        for i, hits in zip(idx, tree.query_ball_point([(lat, points[i]["lon"] * k) for i in idx], REACH)):
            who.append(np.full(len(hits), i)); I.append(a[hits]); J.append(b[hits])
    cat = lambda x: np.concatenate(x).astype(int) if x else np.zeros(0, int)
    return cat(who), cat(I), cat(J)


def point_tiers(rain, own, n, lats, res):
    """[(tier, mm the tier was read from)] per outlook point: the highest tier reached over
    MIN_AREA_KM2 of the cells the point speaks for."""
    import numpy as np
    who, I, J = own
    v = rain[I, J]
    f = np.where(lats[I] > TROPIC, 1.0, SOUTH)
    area = (res * 111.2) ** 2 * np.cos(np.radians(lats[I]))
    tier = np.zeros(n, int)
    for lvl, mm in enumerate(TIERS_MM, 1):
        km2 = np.bincount(who, weights=np.where(v >= mm * f, area, 0.0), minlength=n)
        tier = np.where(km2 >= MIN_AREA_KM2, lvl, tier)
    # the total that MIN_AREA_KM2 of the point's cells reach: wettest first, stop when the area is met
    order = np.lexsort((-v, who))
    w, vs, ar = who[order], v[order], area[order]
    before = np.cumsum(ar) - ar
    first = np.searchsorted(w, np.arange(n))
    start = np.where(first < len(w), before[np.minimum(first, max(len(w) - 1, 0))], 0.0) if len(w) else np.zeros(n)
    top = np.full(n, np.inf)
    keep = before - start[w] < MIN_AREA_KM2 - 1e-6
    np.minimum.at(top, w[keep], vs[keep])
    return tier, np.where(np.isfinite(top), top, 0.0)


def ens_window(steps, run, day):
    """(from, to) hours of the ensemble's 24 h block whose middle falls on `day` in eastern time, or
    None. Its totals come only every 24 h from the start of the run, so a 00Z run gives the map's own
    00Z-00Z day and a 12Z run 10 pm to 10 pm AEST. Either way each day gets exactly one block."""
    for hi in steps:
        mid = run + dt.timedelta(hours=hi - 12 + 10)
        if mid.date() == day and hi >= 24:
            return hi - 24, hi
    return None


def ens_rain(erun, windows, workers=12):
    """{day: rain (mm) per member and cell} from the ensemble's member files (model-worker/eps.py in
    the app repo): 10 x 10 blocks of each member's running total, gzipped uint16."""
    import numpy as np
    import fine_grid
    pl = erun.m["plume"]
    B, steps, n = pl["block"], pl["steps"], pl["members"]
    r0, r1, c0, c1 = erun.rows.start, erun.rows.stop, erun.cols.start, erun.cols.stop
    out = {d: np.zeros((n, r1 - r0, c1 - c0), np.float32) for d in windows}

    def block(at):
        by, bx = at
        raw = fine_grid._get("%s/%s/%s/%d_%d.bin.gz" % (fine_grid.BASE, erun.key, pl["dir"], bx, by))
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        q = np.frombuffer(raw, "<u2").reshape(n, len(steps), B, B)
        y0, x0 = by * B - r0, bx * B - c0
        ys, xs = slice(max(y0, 0), min(y0 + B, r1 - r0)), slice(max(x0, 0), min(x0 + B, c1 - c0))
        cut = (slice(None), slice(ys.start - y0, ys.stop - y0), slice(xs.start - x0, xs.stop - x0))

        def total(h):
            if h <= 0:
                return 0.0
            a = q[:, steps.index(h)].astype(np.float32)
            a[a == erun.m.get("nodata", 65535)] = 0.0
            return a * pl["scale"]
        for d, (lo, hi) in windows.items():
            out[d][:, ys, xs] = np.maximum(total(hi) - total(lo), 0)[cut]
    todo = [(by, bx) for by in range(r0 // B, (r1 - 1) // B + 1) for bx in range(c0 // B, (c1 - 1) // B + 1)]
    with cf.ThreadPoolExecutor(workers) as ex:
        list(ex.map(block, todo))
    return out


def chance_tier(p_slight, p_mod):
    """Tier per point from the % of members reaching the Slight and the Moderate total around it."""
    import numpy as np
    t = np.where(p_slight >= CHANCE[0], 1, 0)
    return np.where((p_slight >= CHANCE[1]) & (p_mod >= CHANCE_MOD), 2, t)


def ens_chances(erun, pts, dates):
    """{date: (% of members reaching the Slight total, % reaching the Moderate total) per point}."""
    import numpy as np
    wins = {}
    for date in dates:
        w = ens_window(erun.m["plume"]["steps"], erun.run, dt.date.fromisoformat(date))
        if w:
            wins[date] = w
    if not wins:
        return {}
    res = abs(float(erun.lats[0] - erun.lats[1]))
    own = owners(pts, erun.lats, erun.lons, land_mask(erun.lats, erun.lons, dt.date.fromisoformat(dates[0]).month))
    out = {}
    for date, rain in ens_rain(erun, wins).items():
        t = np.stack([point_tiers(r, own, len(pts), erun.lats, res)[0] for r in rain])
        out[date] = ((t >= 1).mean(0) * 100.0, (t >= 2).mean(0) * 100.0)
    return out


def apply(out, mrun, chances=None, days=DAYS):
    """Raises the flood tier in place. `chances` is ens_chances(), or None without an ensemble (then
    one run alone stops at Moderate). Returns {date: [tier per point]} for the days covered."""
    import numpy as np
    pts, dates = out["points"], out["dates"][:days]
    chances = chances or {}
    n, own, done, raised = len(pts), None, {}, 0
    for j, date in enumerate(dates):
        day = dt.date.fromisoformat(date)
        rain = day_rain(mrun, day) if mrun else None
        tier, top = np.zeros(n, int), np.zeros(n)
        if rain is not None:
            if own is None:
                own = owners(pts, mrun.lats, mrun.lons, land_mask(mrun.lats, mrun.lons, day.month))
            tier, top = point_tiers(rain, own, n, mrun.lats, abs(float(mrun.lats[0] - mrun.lats[1])))
        p1, p2 = chances.get(date, (np.zeros(n), np.zeros(n)))
        if rain is None and date not in chances:
            continue
        # one run on its own: Slight if the ensemble doubts it, Moderate at most if there is no ensemble
        tier = np.where(p1 >= CHANCE[0], tier, np.minimum(tier, 1 if date in chances else 2))
        tier = np.maximum(tier, chance_tier(p1, p2))
        for i, p in enumerate(pts):
            if j >= len(p["d"]) or not tier[i]:
                continue
            rec = p["d"][j]
            if rain is not None:
                rec["rmax"] = int(round(float(top[i])))
            if date in chances:
                rec["rchance"] = int(round(float(p1[i])))
            if tier[i] > int(rec.get("flood") or 0):
                rec["flood"] = int(tier[i])
                raised += 1
        done[date] = [int(t) for t in tier]
    out["rain_totals"] = {"model": mrun.label if mrun else None, "days": len(done), "raised": raised}
    return done


def apply_frames(frame_dir, dates, tiers, pts, mrun):
    """The day's tier in each 3-hour frame with FRAME_MM or more over MIN_AREA_KM2 of the point's
    cells, and always in its wettest one. Returns the number of frames raised."""
    import manual_compose as mc
    import numpy as np
    own = owners(pts, mrun.lats, mrun.lons, land_mask(mrun.lats, mrun.lons, dt.date.fromisoformat(dates[0]).month))
    res = abs(float(mrun.lats[0] - mrun.lats[1]))
    at = {mc.pkey(p["lat"], p["lon"]): i for i, p in enumerate(pts)}
    raised = 0
    for j, date in enumerate(dates):
        t = tiers.get(date)
        path = os.path.join(frame_dir, "d%d.json" % (j + 1))
        if not t or not any(t) or not os.path.exists(path):
            continue
        fd = mc.read_json(path)
        cols, times = fd.get("cols") or [], fd.get("times") or []
        if "flood" not in cols or not times:
            continue
        c, wet = cols.index("flood"), []
        for stamp in times:
            w = window(mrun, dt.datetime.fromisoformat(stamp[:16]).replace(tzinfo=dt.timezone.utc), 3)
            wet.append(np.zeros(len(pts)) if w is None else
                       point_tiers(np.nan_to_num(w, nan=0.0), own, len(pts), mrun.lats, res)[1])
        wet = np.stack(wet)
        n = 0
        for fp in fd["points"]:
            i = at.get(mc.pkey(fp["lat"], fp["lon"]))
            if i is None or not t[i]:
                continue
            best = int(np.argmax(wet[:, i]))
            for s in range(min(len(times), len(fp["f"]))):
                if (wet[s, i] >= FRAME_MM or s == best) and t[i] > (fp["f"][s][c] or 0):
                    fp["f"][s][c] = t[i]
                    n += 1
        if n:
            mc.write_json_atomic(path, fd)
            raised += n
    return raised


def main(path, frame_dir=None):
    try:
        import fine_grid
        import manual_compose as mc
        import numpy, scipy  # noqa: F401
    except Exception as e:   # numpy / scipy / pillow missing on the runner
        print("rain-total layer SKIPPED (%s: %s)" % (type(e).__name__, e))
        return 0
    try:
        out = mc.read_json(path)
        if out.get("rain_totals"):
            print("rain-total layer already applied (%s)" % out["rain_totals"].get("model"))
            return 0
        dates, pts = out["dates"][:DAYS], out["points"]
        mrun = fine_grid.latest_run(cache_dir=os.environ.get("MODEL_CACHE_DIR"))
        if not mrun:
            print("rain-total layer SKIPPED (no complete ECMWF run in the last 40 h)")
            return 0
        chances, ens = {}, "no ensemble"
        try:
            erun = fine_grid.latest_run(prefer=("eps-0p25",), cache_dir=os.environ.get("MODEL_CACHE_DIR"))
            if erun:
                chances = ens_chances(erun, pts, dates)
                ens = "ECMWF ENS %s" % erun.run.strftime("%d/%HZ")
        except Exception as e:   # the single run still counts, capped at Moderate
            print("rain-total layer: ensemble left out (%s: %s)" % (type(e).__name__, e))
        tiers = apply(out, mrun, chances)
        if not tiers:
            print("rain-total layer SKIPPED (%s does not cover %s)" % (mrun.label, ", ".join(dates)))
            return 0
        out["rain_totals"]["ensemble"] = ens
        mc.write_json_atomic(path, out)
        print("rain-total layer: %d point-days raised on %s from %s and %s" % (
            out["rain_totals"]["raised"], ", ".join(tiers), mrun.label, ens))
        for date, t in tiers.items():
            j = dates.index(date)
            top = sorted(((k, p["d"][j].get("rchance", 0), p["d"][j].get("rmax", 0), p["lat"], p["lon"])
                          for p, k in zip(pts, t) if k), reverse=True)[:4]
            if top:
                print("  %s: %s" % (date, "; ".join("tier %d near %.2f,%.2f (%d%% chance, %d mm)" % (
                    k, la, lo, ch, mm) for k, ch, mm, la, lo in top)))
        if frame_dir and os.path.isdir(frame_dir):
            print("rain-total layer: %d 3-hourly frames raised" % apply_frames(frame_dir, dates, tiers, pts, mrun))
    except Exception as e:
        print("rain-total layer SKIPPED (%s: %s)" % (type(e).__name__, e))
    return 0


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "docs/outlook.json",
                  sys.argv[2] if len(sys.argv) > 2 else None))
