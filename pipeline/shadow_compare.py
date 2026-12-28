"""Side-by-side check of our self-hosted Open-Meteo against the paid endpoint (Dec 2026).

The outlook-shadow workflow rebuilds each night's outlook from our own Open-Meteo copy on the
pipeline server and runs this to compare. It publishes nothing: it prints a report, appends it to
the run's summary page. The page says DIFFERENT when the two disagree by more than a rounding hair:
that is what to read before switching.

The run itself goes red only when they disagree badly or the copy has gaps (BAD_* below). They have
never matched exactly, so red for any difference meant a failure email to Josh every night.

  python3 pipeline/shadow_compare.py outlook PROD_DIR SHADOW_DIR
      PROD_DIR and SHADOW_DIR each hold an outlook.json and frames/ (the raw run, as in
      docs/archive/raw). Compares every point, day and field, and the 3-hourly frames.

  python3 pipeline/shadow_compare.py hazards PROD_OUTLOOK_JSON
      Fetches the alert scan's daily heat/snow/gust inputs (extra_hazards.fetch_daily) for every
      point in the run from both endpoints at the same moment and compares them. Needs
      OPENMETEO_KEY (paid), OM_SELF_KEY and OM_SELF_HOST in the environment. Never prints a key.

Stdlib only.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

MAX_MISSING_FRAC = 0.01   # a point or two lost to a transient fetch failure on either side is fine
MAX_DIFF_FRAC = 0.01      # numeric fields: share of point-days allowed to differ at all
TOL = 1e-6
BAD_CAT_FRAC = 0.05       # risk category differs on more than this share of point-days (6 and 16 Dec did)
BAD_DAILY = 2.0           # a daily value this far apart (deg C, cm, km/h) is a real difference ...
BAD_DAILY_FRAC = 0.01     # ... when more than this share of point-days have it


def report(lines, ok):
    text = "\n".join(lines) + "\n"
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(text + "\n")
    return 0 if ok else 1


def key(p):
    return "%.2f,%.2f" % (p["lat"], p["lon"])


def verdict(ok, bad):
    return "identical (within rounding)" if ok else "DIFFERENT, check before switching" + (" (badly)" if bad else "")


def num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def compare_outlook(prod_dir, shadow_dir):
    a = json.load(open(os.path.join(prod_dir, "outlook.json")))
    b = json.load(open(os.path.join(shadow_dir, "outlook.json")))
    lines = ["## Outlook: paid Open-Meteo vs self-hosted", "",
             "| | Paid (published) | Self-hosted |", "|---|---|---|",
             "| Run time | %s | %s |" % (a.get("run_date"), b.get("run_date")),
             "| Model | %s | %s |" % (a.get("model"), b.get("model")),
             "| Days | %s to %s | %s to %s |" % (a["dates"][0], a["dates"][-1], b["dates"][0], b["dates"][-1]),
             "| Points | %d | %d |" % (len(a["points"]), len(b["points"])), ""]
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        lines += ["_Manual run: unless it started within about an hour of the nightly outlook, the two "
                  "builds used different ECMWF runs, so differences here are expected and say nothing "
                  "about the self-hosted copy. Judge by the automatic runs after each outlook._", ""]
    if a["dates"] != b["dates"] or a.get("model") != b.get("model"):
        lines.append("**Not comparable:** the two runs cover different dates or models.")
        return report(lines, False)

    pa = {key(p): p for p in a["points"]}
    pb = {key(p): p for p in b["points"]}
    common = sorted(set(pa) & set(pb))
    only_a, only_b = len(set(pa) - set(pb)), len(set(pb) - set(pa))
    total = max(len(pa), len(pb), 1)

    cat_diffs, field_diffs, field_max, point_days = [], {}, {}, 0
    for k in common:
        for j, (da, db) in enumerate(zip(pa[k]["d"], pb[k]["d"])):
            point_days += 1
            if da.get("cat") != db.get("cat"):
                cat_diffs.append((k, a["dates"][j], da.get("cat"), db.get("cat")))
            for f in set(da) | set(db):
                va, vb = da.get(f), db.get(f)
                if num(va) and num(vb):
                    d = abs(va - vb)
                    if d > TOL:
                        field_diffs[f] = field_diffs.get(f, 0) + 1
                        field_max[f] = max(field_max.get(f, 0), d)
                elif va != vb:
                    field_diffs[f] = field_diffs.get(f, 0) + 1

    frame_diffs = frame_cells = 0
    for j in range(1, 9):
        fa_path = os.path.join(prod_dir, "frames", "d%d.json" % j)
        fb_path = os.path.join(shadow_dir, "frames", "d%d.json" % j)
        if not (os.path.exists(fa_path) and os.path.exists(fb_path)):
            continue
        fa = {key(p): p["f"] for p in json.load(open(fa_path))["points"]}
        fb = {key(p): p["f"] for p in json.load(open(fb_path))["points"]}
        for k in set(fa) & set(fb):
            for ra, rb in zip(fa[k], fb[k]):
                for va, vb in zip(ra, rb):
                    frame_cells += 1
                    if (num(va) and num(vb) and abs(va - vb) > TOL) or (not (num(va) and num(vb)) and va != vb):
                        frame_diffs += 1

    worst_field = max(field_diffs.values()) if field_diffs else 0
    ok = (not cat_diffs and (only_a + only_b) / total <= MAX_MISSING_FRAC
          and worst_field / max(point_days, 1) <= MAX_DIFF_FRAC)
    lines += ["| Check | Result |", "|---|---|",
              "| Points in both | %d (paid only %d, self-hosted only %d) |" % (len(common), only_a, only_b),
              "| Point-days with a different risk category | **%d** of %d |" % (len(cat_diffs), point_days),
              "| Fields that differ anywhere | %s |" % (", ".join("%s (%d, max %.3g)" % (f, n, field_max.get(f, 0))
                                                            for f, n in sorted(field_diffs.items())) or "none"),
              "| 3-hourly frame values that differ | %d of %d |" % (frame_diffs, frame_cells), ""]
    for k, date, ca, cb in cat_diffs[:20]:
        lines.append("- %s on %s: paid category %s, self-hosted %s" % (k, date, ca, cb))
    bad = (len(cat_diffs) / max(point_days, 1) > BAD_CAT_FRAC or (only_a + only_b) / total > MAX_MISSING_FRAC)
    lines.append("**Result: %s**" % verdict(ok, bad))
    return report(lines, not bad)


def compare_hazards(prod_outlook):
    import extra_hazards
    paid_key = os.environ.get("OPENMETEO_KEY", "")
    self_key = os.environ.get("OM_SELF_KEY", "")
    self_host = os.environ.get("OM_SELF_HOST", "")
    lines = ["## Alert-scan inputs (daily max/min temperature, snow, gusts)", ""]
    if not (paid_key and self_key and self_host):
        lines.append("Skipped: OPENMETEO_KEY, OM_SELF_KEY or OM_SELF_HOST is not set.")
        return report(lines, False)
    points = json.load(open(prod_outlook))["points"]
    paid = extra_hazards.fetch_daily(points, paid_key, host="customer-api.open-meteo.com")
    mine = extra_hazards.fetch_daily(points, self_key, host=self_host)
    names = ("max temp", "min temp", "snow", "gust")
    diffs, maxd, nulls_self, cells = [0] * 4, [0.0] * 4, 0, 0
    far = [0] * 4
    for k, days in paid.items():
        for date, va in days.items():
            vb = mine.get(k, {}).get(date)
            if vb is None:   # the self-hosted copy has no such point or date at all
                diffs = [d + 1 for d in diffs]
                nulls_self += 4
                continue
            for i in range(4):
                cells += 1
                if vb[i] is None and va[i] is not None:
                    nulls_self += 1
                if num(va[i]) and num(vb[i]):
                    d = abs(va[i] - vb[i])
                    if d > TOL:
                        diffs[i] += 1
                        maxd[i] = max(maxd[i], d)
                        far[i] += d > BAD_DAILY
                elif va[i] != vb[i]:
                    diffs[i] += 1
    n = sum(len(v) for v in paid.values())
    ok = nulls_self == 0 and max(diffs) / max(n, 1) <= MAX_DIFF_FRAC
    bad = nulls_self > 0 or n == 0 or max(far) / max(n, 1) > BAD_DAILY_FRAC
    lines += ["%d points x 8 days fetched from both at the same moment." % len(paid), "",
              "| Value | Point-days that differ | Largest difference |", "|---|---|---|"]
    lines += ["| %s | %d of %d | %.3g |" % (names[i], diffs[i], n, maxd[i]) for i in range(4)]
    lines += ["", "Empty values from the self-hosted copy: %d" % nulls_self, "",
              "**Result: %s**" % verdict(ok, bad)]
    return report(lines, not bad)


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "outlook":
        sys.exit(compare_outlook(sys.argv[2], sys.argv[3]))
    if len(sys.argv) >= 3 and sys.argv[1] == "hazards":
        sys.exit(compare_hazards(sys.argv[2]))
    sys.exit(__doc__)
