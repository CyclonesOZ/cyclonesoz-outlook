#!/usr/bin/env python3
"""Heavy-rain storms on the public outlook's Excessive Rainfall layer.

Josh, 17 Dec 2026: "I want to build some kind of algorithm for severe thunderstorms resulting in
heavy rainfall ... yesterday should have flagged a heavy rainfall risk through southeast Queensland",
then, on the plan to put it into the outlook's Excessive Rainfall layer: "Yes, build it".

The layer's own rule (build_outlook.R flood_cat) needs 60 mm in a day or 40 mm in an hour from one
deterministic run south of the Tropic, and lit up one point in the first 17 days of December. This
adds the morning email's heavy-rain storm rule (fine_areas.storm_rain_tiers: very moist, unstable air
with model storms nearby, from our own ECMWF grids) for days 1-3:

  * tier 1 -> Slight (1), tier 2 -> Moderate (2). High (3) stays with the rainfall-total rule.
  * only south of the Tropic of Capricorn, the same line flood_cat splits on; north of it the layer
    is exactly as before (heavy rain in the tropics is not significant on its own, Josh's words).
  * only where the outlook's category is TSTM or higher. Run here on the model's category, and again
    by manual_compose.harmonise on every day the forecaster publishes, against his category.

Each point-day the rule reaches carries "srain" (its tier), and where it raised the layer, "fq" (the
rainfall-total tier it replaced), so manual_compose can take the storm part back out, or put it in,
when the forecaster's category differs from the model's.

Run by build_outlook.R right after it writes docs/outlook.json, before the raw copy, so the raw run
and everything composed from it carry the layer. It never fails the build: without the model grids
(no key, no numpy/scipy, no recent run) it says why and leaves the file exactly as it was. Writes the
file atomically.

    python3 pipeline/storm_rain_layer.py [docs/outlook.json]
"""
import json
import os
import sys
import tempfile

DAYS = 3                 # the days the rule was measured on (day 1 and 2 hit rates in fine_areas.py)
TROPIC = -23.5           # build_outlook.R flood_cat: nz(lat) > -23.5 is the tropical north


def apply(out, fine, step):
    """Adds the heavy-rain storm tiers to out's flood field in place. fine is a fine_areas.FineDays
    for out's first days, step the outlook's grid step. Returns the number of point-days raised."""
    import fine_areas
    patched = fine_areas.patch_run(out, fine, step)   # a copy with each point's "flash" tier
    raised = 0
    for p, q in zip(out["points"], patched["points"]):
        if p["lat"] > TROPIC:
            continue
        for d, dq in list(zip(p["d"], q["d"]))[:DAYS]:
            s = int(dq.get("flash") or 0)
            if s <= 0:
                continue
            d["srain"] = s
            base = int(d.get("flood") or 0)
            if (d.get("cat") or 0) >= 1 and s > base:
                d["fq"] = base
                d["flood"] = s
                raised += 1
    out["storm_rain"] = {"model": fine.run.label, "days": len(fine.dates), "raised": raised}
    return raised


def _write_atomic(path, obj):
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, separators=(",", ":"), ensure_ascii=False)
    os.replace(tmp, path)


def main(path):
    try:
        import fine_grid
        import fine_areas
        import morning_email
    except Exception as e:   # numpy / scipy / pillow missing on the runner
        print("storm-rain layer SKIPPED (%s: %s)" % (type(e).__name__, e))
        return 0
    try:
        with open(path) as f:
            out = json.load(f)
        if out.get("storm_rain"):
            print("storm-rain layer already applied (%s)" % out["storm_rain"].get("model"))
            return 0
        mrun = fine_grid.latest_run(cache_dir=os.environ.get("MODEL_CACHE_DIR"))
        if not mrun:
            print("storm-rain layer SKIPPED (no complete ECMWF run in the last 40 h)")
            return 0
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "alerts", "thresholds.json")) as f:
                cfg = json.load(f).get("fine")
        except (OSError, ValueError):
            cfg = None
        fine = fine_areas.FineDays(mrun, out["dates"][:DAYS], cfg)
        if not fine.dates:
            print("storm-rain layer SKIPPED (%s does not cover %s)" % (mrun.label, ", ".join(out["dates"][:DAYS])))
            return 0
        raised = apply(out, fine, morning_email._grid_step(out))
        _write_atomic(path, out)
        print("storm-rain layer: %d point-days raised on %s from %s" % (raised, ", ".join(fine.dates), mrun.label))
    except Exception as e:
        print("storm-rain layer SKIPPED (%s: %s)" % (type(e).__name__, e))
    return 0


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "docs/outlook.json"))
