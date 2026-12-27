#!/usr/bin/env python3
"""Alert scan: check the raw model run against alerts/thresholds.json and tell Josh.

Step 1 of the postcode-alert system. It only DETECTS and EMAILS the forecaster. It publishes
nothing to subscribers and writes nothing the map reads.

    python3 pipeline/alert_scan.py                 # scan the latest raw run, update state, email
    python3 pipeline/alert_scan.py --dry-run       # print the email, touch no state, send nothing
    python3 pipeline/alert_scan.py --backtest      # replay every raw run in the archive, show noise

Reads  docs/archive/raw/outlook.json  (the untouched model run, NOT the published outlook, which
       carries the forecaster's own edits and would mostly alert him to his own forecast).
Writes state.json (open events + what he was last told), last_email.txt and proposals.json to
ALERT_STATE_DIR (default .alert-state/, gitignored). Never into docs/: the repo and its Pages site
are public. The workflow stores that folder encrypted in state/alerts.tar.enc (alert-scan.yml).

Forecast "days" are 00Z-24Z UTC (see build_outlook.R om_url): 10am-10am in QLD, 11am-11am in
NSW/VIC in daylight saving, 8am-8am in WA. Windows are printed in local time for that reason.

Email goes out over SMTP when ALERT_SMTP_HOST is set (ALERT_SMTP_PORT, ALERT_SMTP_USER,
ALERT_SMTP_PASS, ALERT_FROM, ALERT_TO); otherwise it is only printed and saved. A heartbeat email
is sent every run so silence can never be mistaken for "nothing found".

Standard library only, so it runs before any R package install and cannot break the build.
"""
import argparse
import datetime as dt
import glob
import json
import math
import os
import smtplib
import sys
import time
from email.message import EmailMessage
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from regions import Regions, resolve_value  # noqa: E402  (needs the sys.path line above)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(ROOT, "docs", "archive", "raw", "outlook.json")
PUBLISHED = os.path.join(ROOT, "docs", "outlook.json")
DISTRICTS = os.path.join(ROOT, "docs", "districts.geo.json")
THRESHOLDS = os.path.join(ROOT, "alerts", "thresholds.json")
# Private: the open events, the last email and the draft proposals are Front Line material.
STATE_DIR = os.environ.get("ALERT_STATE_DIR") or os.path.join(ROOT, ".alert-state")
STATE = os.path.join(STATE_DIR, "state.json")
LAST_EMAIL = os.path.join(STATE_DIR, "last_email.txt")

CAT_NAMES = {0: "none", 1: "TSTM", 2: "MRGL", 3: "MDT", 4: "HIGH"}
OPS = {
    ">=": lambda a, b: a >= b,
    ">": lambda a, b: a > b,
    "<=": lambda a, b: a <= b,
    "<": lambda a, b: a < b,
    "==": lambda a, b: a == b,
}


# --------------------------------------------------------------------------- rules

def load_json(path):
    with open(path) as f:
        return json.load(f)


def load_run(path):
    """Load a raw run. Runs archived before 8 Oct 2026 have no 'dates'; day 1 is the AWST date in
    the archive file name (the pipeline anchors day 1 to the AWST calendar date)."""
    run = load_json(path)
    if "dates" not in run:
        d0 = dt.date.fromisoformat(os.path.basename(path)[:10])
        run["dates"] = [(d0 + dt.timedelta(days=i)).isoformat() for i in range(len(run["days"]))]
    add_rolling_rain(run)
    return run


def add_rolling_rain(run):
    """rain3 / rain5: model rain summed over the 3 / 5 days ending on each day (shorter at the start of
    the run). A week of steady 30 mm days is one event; no single day shows it."""
    for p in run["points"]:
        r = [(d.get("rain") or 0) for d in p["d"]]
        for i, d in enumerate(p["d"]):
            d["rain3"] = round(sum(r[max(0, i - 2):i + 1]), 1)
            d["rain5"] = round(sum(r[max(0, i - 4):i + 1]), 1)


def rule_fires(rule, rec, region=None, bars=None, series=None, di=None):
    """True if every condition holds. A missing field never fires (no guessing).

    `region` is the climate region of the point being evaluated, so a condition value may be
    a per-region bar instead of one national number — 40 mm is a significant day in the arid
    interior and an ordinary one on the tropical Queensland coast. A plain numeric value and
    region=None behave exactly as before.

    A condition with `accumulate_days: N` sums its field over N consecutive model days starting
    at this one, instead of testing the single day. Josh's own heavy-rainfall alerts are issued
    over 4-7 day validity windows on multi-day totals: measured against the 13 alerts in
    alerts/issued-calibration.json, the model's single-day peak over the alerted area was only
    25-46 mm, so no single-day bar that is not absurdly low can see the events he actually calls.
    The 3-day totals for the same events were 49-86 mm, which is separable. Needs `series` (the
    point's day list) and `di`; a window running past the end of the run does not fire, so a
    partial window can never look like a small total.
    """
    for c in rule["when"]:
        window = c.get("accumulate_days")
        if window:
            if series is None or di is None or di + window > len(series):
                return False
            v = sum((series[i].get(c["field"]) or 0) for i in range(di, di + window))
        else:
            v = rec.get(c["field"])
            if v is None:
                return False
        limit = resolve_value(c["value"], region, bars)
        if not OPS[c["op"]](v, limit):
            return False
    return True


def point_key(p):
    return "%.2f,%.2f" % (p["lat"], p["lon"])


def published_index(published):
    """{point key: {date: record}} from the published (Josh-edited) outlook."""
    if not published:
        return {}
    dates = published.get("dates", [])
    return {point_key(p): {dates[i]: d for i, d in enumerate(p["d"]) if i < len(dates)} for p in published["points"]}


def triggered_points(run, th, regions=None, pub_idx=None):
    """{day_index: {point_index: [rule ids]}} for the days the scan covers.

    Each point is resolved to a climate region once and that region is handed to every rule,
    so region-relative bars (thresholds.json region_bars) apply per point. With regions=None
    every rule falls back to its national default, which is the pre-region behaviour.

    A rule with "source": "published" reads Josh's edited map (his storm categories, hail and wind
    tiers) instead of the raw model run, wherever the published map has that point and day."""
    lo, hi = th["scan_days"]
    bars = th.get("region_bars")
    out = {}
    point_region = {}
    if regions is not None:
        for pi, p in enumerate(run["points"]):
            point_region[pi] = regions.region_for(p.get("lat"), p.get("lon"))
    for di in range(lo - 1, min(hi, len(run["dates"]))):
        hits = {}
        date = run["dates"][di]
        for pi, p in enumerate(run["points"]):
            if di >= len(p["d"]):
                continue
            rec = p["d"][di]
            reg = point_region.get(pi)
            prec = pub_idx.get(point_key(p), {}).get(date) if pub_idx else None
            ids = [r["id"] for r in th["rules"]
                   if r["days"][0] - 1 <= di <= r["days"][1] - 1
                   and rule_fires(r, prec if (r.get("source") == "published" and prec is not None) else rec,
                                  reg, bars, p["d"], di)]
            if ids:
                hits[pi] = ids
        if hits:
            out[di] = hits
    return out


# --------------------------------------------------------------------------- geometry

def deg_dist(a, b):
    """Rough distance in degrees, longitude shrunk by latitude."""
    mlat = math.radians((a[0] + b[0]) / 2)
    return math.hypot(a[0] - b[0], (a[1] - b[1]) * math.cos(mlat))


def clusters(points, idxs, neighbour_deg):
    """Connected groups of triggered points that touch (incl. diagonals on the model grid)."""
    idxs = list(idxs)
    seen, groups = set(), []
    for start in idxs:
        if start in seen:
            continue
        seen.add(start)
        stack, group = [start], []
        while stack:
            cur = stack.pop()
            group.append(cur)
            a = (points[cur]["lat"], points[cur]["lon"])
            for o in idxs:
                if o not in seen and deg_dist(a, (points[o]["lat"], points[o]["lon"])) <= neighbour_deg:
                    seen.add(o)
                    stack.append(o)
        groups.append(sorted(group))
    return groups


def in_ring(x, y, ring):
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def in_geometry(x, y, geom):
    polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
    for poly in polys:
        if in_ring(x, y, poly[0]) and not any(in_ring(x, y, h) for h in poly[1:]):
            return True
    return False


class Districts:
    def __init__(self, path):
        try:
            self.features = load_json(path)["features"]
        except (OSError, ValueError, KeyError):
            self.features = []

    def name_at(self, lat, lon):
        for f in self.features:
            if in_geometry(lon, lat, f["geometry"]):
                return f["properties"]["name"]
        return None

    def names_for(self, pts):
        """Districts covered by the points, most points first."""
        counts = {}
        for lat, lon in pts:
            n = self.name_at(lat, lon)
            if n:
                counts[n] = counts.get(n, 0) + 1
        return [n for n, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def tz_for(lat, lon):
    """Crude state-level zone so windows read in local time. Good enough for a label, not for
    routing; the postcode layer will use real boundaries."""
    if lon < 129:
        return ZoneInfo("Australia/Perth")
    if lat > -26 and lon < 138:
        return ZoneInfo("Australia/Darwin")
    if lon < 141 and lat <= -26:
        return ZoneInfo("Australia/Adelaide")
    if lat > -29 and lon >= 138:
        return ZoneInfo("Australia/Brisbane")
    return ZoneInfo("Australia/Sydney")


def local_window(date_str, lat, lon):
    start = dt.datetime.fromisoformat(date_str).replace(tzinfo=dt.timezone.utc)
    tz = tz_for(lat, lon)
    a, b = start.astimezone(tz), (start + dt.timedelta(days=1)).astimezone(tz)
    return "%s %s to %s %s" % (a.strftime("%a %-d %b %H:%M"), a.tzname(), b.strftime("%a %-d %b %H:%M"), b.tzname())


# --------------------------------------------------------------------------- events

def build_events(run, th, districts, published=None, regions=None):
    """One event per (date, connected cluster) that satisfies some rule's min_points."""
    pts = run["points"]
    rules = {r["id"]: r for r in th["rules"]}
    pub_idx = {d: i for i, d in enumerate(published["dates"])} if published else {}
    pidx = published_index(published)
    events = []
    for di, hits in sorted(triggered_points(run, th, regions, pidx).items()):
        date = run["dates"][di]
        for group in clusters(pts, hits, th["neighbour_deg"]):
            per_rule = {}
            for pi in group:
                for rid in hits[pi]:
                    per_rule.setdefault(rid, []).append(pi)
            live = {rid: m for rid, m in per_rule.items() if len(m) >= rules[rid]["min_points"]}
            if not live:
                continue
            members = sorted({pi for m in live.values() for pi in m})
            from_pub = any(rules[rid].get("source") == "published" for rid in live) and bool(pidx)
            recs = [(pidx.get(point_key(pts[pi]), {}).get(date) if from_pub else None) or pts[pi]["d"][di] for pi in members]
            lat = sum(pts[pi]["lat"] for pi in members) / len(members)
            lon = sum(pts[pi]["lon"] for pi in members) / len(members)
            ev = {
                "date": date,
                "lead": di + 1,
                "points": [point_key(pts[pi]) for pi in members],
                "n_points": len(members),
                "centroid": [round(lat, 2), round(lon, 2)],
                "bbox": [round(min(pts[pi]["lat"] for pi in members), 2), round(min(pts[pi]["lon"] for pi in members), 2),
                         round(max(pts[pi]["lat"] for pi in members), 2), round(max(pts[pi]["lon"] for pi in members), 2)],
                "rules": sorted(live, key=lambda r: (-rules[r]["level"], r)),
                "level": max(rules[r]["level"] for r in live),
                # which points fired each rule, so the morning email can split one very wide area into
                # several and still know what each part reaches on its own (morning_email.split_wide)
                "rule_points": {r: sorted(point_key(pts[pi]) for pi in m) for r, m in live.items()},
                "districts": districts.names_for([(pts[pi]["lat"], pts[pi]["lon"]) for pi in members])[:6],
                "regions": (sorted({regions.region_for(pts[pi]["lat"], pts[pi]["lon"]) for pi in members})
                            if regions is not None else []),
                "peak": dict(
                    {f: max(r.get(f, 0) for r in recs) for f in
                     ("cape", "shear", "scp", "ship", "dcape", "rain", "hail", "wind", "cat", "heat", "snow72")},
                    # Largest 3-day rain total opening on this day, across the cluster's points.
                    rain3=max((sum((pts[pi]["d"][i].get("rain") or 0)
                                   for i in range(di, min(di + 3, len(pts[pi]["d"]))))
                               for pi in members), default=0),
                ),
                "window_local": local_window(date, lat, lon),
                "basis": "published map" if from_pub else "raw model run",
                # an accumulation rule (rain over 5 days) is about rain that fell BEFORE the day it fires,
                # so the event starts at the beginning of its window, not on the day the total crosses the line
                "start_date": max(dt.date.fromisoformat(date) - dt.timedelta(days=max(rules[rid].get("window_days", 1) for rid in live) - 1),
                                  dt.date.fromisoformat(run["dates"][0])).isoformat(),
            }
            if date in pub_idx:
                j = pub_idx[date]
                ev["published_cat_max"] = max(pts_pub["d"][j].get("cat", 0)
                                              for pts_pub in published["points"]
                                              if point_key(pts_pub) in set(ev["points"]) and j < len(pts_pub["d"]))
                # The points Josh's published map calls HIGH that day: the storm alert's "very dangerous"
                # outline is drawn from these, not from the model's own wind and hail tiers (which put a red
                # outline over 79 points on a day his map had no HIGH at all).
                ev_pts = set(ev["points"])
                ev["published_high"] = sorted(point_key(pp) for pp in published["points"]
                                              if point_key(pp) in ev_pts and j < len(pp["d"]) and (pp["d"][j].get("cat") or 0) >= 4)
            events.append(ev)
    return events


def overlap(a, b):
    sa, sb = set(a["points"]), set(b["points"])
    return len(sa & sb) / max(1, min(len(sa), len(sb)))


def match_events(new, old):
    """Pair tonight's events with last scan's, same date, best overlap first. Returns
    (pairs, unmatched_new, unmatched_old)."""
    cand = sorted(((overlap(n, o), i, j) for i, n in enumerate(new) for j, o in enumerate(old)
                   if n["date"] == o["date"]), reverse=True)
    used_n, used_o, pairs = set(), set(), []
    for ov, i, j in cand:
        if ov > 0 and i not in used_n and j not in used_o:
            used_n.add(i)
            used_o.add(j)
            pairs.append((i, j))
    return (pairs, [i for i in range(len(new)) if i not in used_n],
            [j for j in range(len(old)) if j not in used_o])


def classify(ev, told, esc):
    """Compare an event with what the forecaster was last told. None = nothing worth an email."""
    if told is None:
        return "NEW"
    if ev["level"] > told["level"]:
        return "ESCALATED"
    if ev["n_points"] >= told["n_points"] * esc["area_factor"] and ev["n_points"] - told["n_points"] >= esc["area_min_extra_points"]:
        return "ESCALATED"
    if ev["level"] < told["level"] or ev["n_points"] * esc["area_factor"] <= told["n_points"]:
        return "WEAKENED"
    if deg_dist(ev["centroid"], told["centroid"]) >= esc["shift_deg"]:
        return "SHIFTED"
    return None


def told_snapshot(ev):
    return {k: ev[k] for k in ("level", "n_points", "centroid", "rules")}


def scan(run, th, state, districts, published=None, regions=None):
    """Returns (report, new_state). report = {'changes': [...], 'quiet': [...], 'events': [...]}"""
    events = build_events(run, th, districts, published, regions)
    today = run["dates"][0]
    old = [e for e in state.get("events", []) if e["date"] >= today]
    pairs, fresh, gone = match_events(events, old)
    esc = th["escalation"]
    keep, changes, quiet = [], [], []
    stamp = {e["date"]: 0 for e in old}
    for e in old:
        stamp[e["date"]] += 1

    def new_id(date):
        stamp[date] = stamp.get(date, 0) + 1
        return "%s-%d" % (date.replace("-", ""), stamp[date])

    for i, j in pairs:
        ev, prev = events[i], old[j]
        ev["id"], ev["first_seen"] = prev["id"], prev.get("first_seen", run["run_date"])
        if prev.get("episode_id"):
            ev["episode_id"] = prev["episode_id"]
        told = prev.get("told")
        status = classify(ev, told, esc)
        if status:
            ev["told"] = told_snapshot(ev)
            ev["prev"] = told
            changes.append((status, ev))
        else:
            ev["told"] = told
            quiet.append(ev)
        keep.append(ev)
    for i in fresh:
        ev = events[i]
        ev["id"], ev["first_seen"] = new_id(ev["date"]), run["run_date"]
        ev["told"] = told_snapshot(ev)
        ev["prev"] = None
        changes.append(("NEW", ev))
        keep.append(ev)
    for j in gone:
        prev = old[j]
        if prev.get("told"):
            changes.append(("CLEARED", prev))
    order = {"NEW": 0, "ESCALATED": 1, "SHIFTED": 2, "WEAKENED": 3, "CLEARED": 4}
    changes.sort(key=lambda c: (order[c[0]], c[1]["date"]))
    import episodes
    eps = episodes.annotate(keep)
    for status, ev in changes:                      # CLEARED events come from the old state
        if status == "CLEARED" and "episode_id" not in ev:
            ev["episode_id"], ev["episode_kind"], ev["episode_day"], ev["episode_days"] = "E-" + ev["id"], "one_off", 1, 1
    # rule_points is for this run's email only: kept out of the saved state, which would double in size
    new_state = {"run_date": run["run_date"],
                 "events": [{k: v for k, v in e.items() if k != "rule_points"} for e in sorted(keep, key=lambda e: (e["date"], e["id"]))]}
    return {"changes": changes, "quiet": quiet, "events": keep, "episodes": eps}, new_state


# --------------------------------------------------------------------------- email

def fmt_peak(p):
    # rain3 is shown beside the single-day figure because a 3-day rule fires on the window that
    # STARTS at this day: a day with 0 mm of its own can legitimately open a wet 3-day window, and
    # "Persistent rain ... rain up to 0 mm" reads like a bug when it is not.
    rain = "rain up to %.0f mm" % p["rain"]
    if p.get("rain3"):
        rain += " (%.0f mm over 3 days from this one)" % p["rain3"]
    return "CAPE %d, shear %d kt, SCP %.1f, SHIP %.1f, DCAPE %d, %s; hail tier %d, wind tier %d" % (
        p["cape"], p["shear"], p["scp"], p["ship"], p["dcape"], rain, p["hail"], p["wind"])


def describe(status, ev, rule_labels):
    lines = ["%s  %s  (day %d)" % (status, dt.date.fromisoformat(ev["date"]).strftime("%a %-d %b"), ev["lead"])]
    if status == "CLEARED":
        lines.append("   No longer triggered by the latest run. Last told: %d points, %s."
                     % (ev["told"]["n_points"], ", ".join(ev["told"]["rules"])))
        lines.append("   Was in: " + (", ".join(ev["districts"]) or "unnamed district"))
        return "\n".join(lines)
    lines.append("   Where:   " + (", ".join(ev["districts"]) or "no named district") +
                 "  [centre %.1f, %.1f; %d model points]" % (ev["centroid"][0], ev["centroid"][1], ev["n_points"]))
    lines.append("   Window:  %s  (model day is 00Z-24Z)" % ev["window_local"])
    lines.append("   Why:     " + "; ".join(rule_labels.get(r, r) for r in ev["rules"]))
    lines.append("   Peak:    " + fmt_peak(ev["peak"]))
    if "published_cat_max" in ev:
        lines.append("   Your published map: up to %s over these points" % CAT_NAMES.get(ev["published_cat_max"], "?"))
    if ev.get("prev"):
        pv = ev["prev"]
        lines.append("   Was:     %d points, level %d  ->  now %d points, level %d"
                     % (pv["n_points"], pv["level"], ev["n_points"], ev["level"]))
    return "\n".join(lines)


LEVEL_NAMES = {1: "Minor", 2: "Moderate", 3: "Significant", 4: "Major"}


def _day(d):
    return dt.date.fromisoformat(d).strftime("%a %-d %b")


def describe_episode(ep, items, labels):
    """One block per episode: what it is, how long it runs, peak day, a line per day."""
    status = {ev["id"]: st for st, ev in items}
    group = {"thunderstorm": "Thunderstorms", "rain": "Heavy rain", "fire": "Fire weather", "heat": "Heatwave",
             "snow": "Snow"}.get(ep["group"], ep["group"])
    if ep["kind"] == "one_off":
        head = "ONE-OFF  %s  %s" % (_day(ep["first_date"]), group) if ep["first_date"] == ep["last_date"] else \
            "ONE-OFF  %s to %s  %s" % (_day(ep["first_date"]), _day(ep["last_date"]), group)
    else:
        head = "MULTI-DAY EPISODE  %s to %s  (%d days)  %s" % (
            _day(ep["first_date"]), _day(ep["last_date"]), ep["span_days"], group)
    peak = [e for e in ep["events"] if e["date"] == ep["peak_date"] and e["level"] == ep["peak_level"]][0]
    lines = [head,
             "   Peak:    %s on %s, %d model points" % (LEVEL_NAMES.get(ep["peak_level"], "level %d" % ep["peak_level"]),
                                                      _day(ep["peak_date"]), peak["n_points"]),
             "   Where:   " + (", ".join(ep["districts"]) or "no named district")]
    if ep["kind"] == "multi_day":
        lines.append("   By day:")
        for e in sorted(ep["events"], key=lambda e: e["date"]):
            tag = ("  [%s]" % status[e["id"]]) if e["id"] in status else ""
            lines.append("      %-10s %-12s %3d pts  %s%s" % (_day(e["date"]), LEVEL_NAMES.get(e["level"], e["level"]),
                                                              e["n_points"], "; ".join(labels.get(r, r) for r in e["rules"][:2]), tag))
    else:
        lines.append("   " + describe(status.get(peak["id"], "NEW"), peak, labels).replace("\n", "\n   "))
    lines.append("   Basis:   " + ("your published (edited) map" if peak.get("basis") == "published map" else "raw model run"))
    return "\n".join(lines)


def compose_email(run, th, report, mode_note):
    labels = {r["id"]: r["label"] for r in th["rules"]}
    ch, q = report["changes"], report["quiet"]
    eps = report.get("episodes") or []
    changed, cleared = {}, []
    for st, ev in ch:
        if st == "CLEARED":
            cleared.append(ev)
        else:
            changed.setdefault(ev.get("episode_id", "E-" + ev["id"]), []).append((st, ev))
    active = [ep for ep in eps if ep["episode_id"] in changed]
    quiet_eps = [ep for ep in eps if ep["episode_id"] not in changed]
    n_multi = sum(ep["kind"] == "multi_day" for ep in active)
    run_local = dt.datetime.fromisoformat(run["run_date"].replace("Z", "+00:00")).astimezone(ZoneInfo("Australia/Perth"))
    head = (("ACTION: %d episode(s) to look at (%d multi-day, %d one-off)" % (len(active), n_multi, len(active) - n_multi))
            if active else ("ACTION: %d cleared" % len(cleared)) if cleared else "Scan complete: nothing new")
    subject = "[Front Line] %s (model run %s AWST)" % (head, run_local.strftime("%a %-d %b %H:%M"))
    body = [mode_note, "",
            "Model: %s, second opinion %s. Run %s UTC. Scanned days %d-%d against alerts/thresholds.json."
            % (run["model"], run["second_opinion"], run["run_date"], th["scan_days"][0], th["scan_days"][1]),
            "%d daily detections grouped into %d episodes (%d multi-day, %d one-off). Thunderstorm rules read your published map."
            % (len(report.get("events", [])), len(eps), sum(e["kind"] == "multi_day" for e in eps),
               sum(e["kind"] == "one_off" for e in eps)), ""]
    for ep in active:
        body += [describe_episode(ep, changed[ep["episode_id"]], labels), ""]
    for ev in cleared:
        body += [describe("CLEARED", ev, labels), ""]
    if not active and not cleared:
        body += ["No new, escalated, shifted, weakened or cleared events since the last email.", ""]
    if quiet_eps:
        body.append("Still open, unchanged since you were last told (%d episodes):" % len(quiet_eps))
        for ep in quiet_eps:
            span = _day(ep["first_date"]) if ep["kind"] == "one_off" else "%s to %s" % (_day(ep["first_date"]), _day(ep["last_date"]))
            body.append("   %s  %s  %s  peak %s  %s" % (ep["episode_id"], span, ep["group"],
                                                          LEVEL_NAMES.get(ep["peak_level"], ep["peak_level"]),
                                                          ", ".join(ep["districts"][:3]) or "-"))
        body.append("")
    body += ["This is an automatic detection. Thunderstorm rules use your published map; every other hazard uses the",
             "raw model run, so it does not know about your edits to those. It is not a forecast and not an official warning."]
    return subject, "\n".join(body)


def send(subject, body):
    host, to = os.environ.get("ALERT_SMTP_HOST"), os.environ.get("ALERT_TO")
    if not host or not to:
        return False
    msg = EmailMessage()
    msg["Subject"], msg["To"] = subject, to
    msg["From"] = os.environ.get("ALERT_FROM") or os.environ.get("ALERT_SMTP_USER") or to
    msg.set_content(body)
    port = int(os.environ.get("ALERT_SMTP_PORT", "587"))
    with smtplib.SMTP(host, port, timeout=60) as s:
        s.starttls()
        if os.environ.get("ALERT_SMTP_USER"):
            s.login(os.environ["ALERT_SMTP_USER"], os.environ.get("ALERT_SMTP_PASS", ""))
        s.send_message(msg)
    return True


# --------------------------------------------------------------------------- modes

def backtest(th, districts):
    """Replay every archived raw run with no memory, to see how noisy the thresholds are."""
    files = sorted(glob.glob(os.path.join(ROOT, "docs", "archive", "raw", "2*.json")))
    print("Backtest: %d raw runs, thresholds %s\n" % (len(files), os.path.relpath(THRESHOLDS, ROOT)))
    print("%-12s %7s  %s" % ("run", "events", "by lead day (1..7)"))
    totals = {r["id"]: 0 for r in th["rules"]}
    n_runs = n_events = 0
    for f in files:
        run = load_run(f)
        evs = build_events(run, th, districts)
        by_lead = [sum(1 for e in evs if e["lead"] == d) for d in range(1, 8)]
        for e in evs:
            for r in e["rules"]:
                totals[r] += 1
        n_runs += 1
        n_events += len(evs)
        print("%-12s %7d  %s" % (os.path.basename(f)[:-5], len(evs), " ".join("%2d" % x for x in by_lead)))
    print("\nMean %.1f events/run if you were re-emailed about everything every night." % (n_events / max(1, n_runs)))
    print("Events by rule (an event can count under several):")
    for rid, n in sorted(totals.items(), key=lambda kv: -kv[1]):
        print("   %-18s %d" % (rid, n))
    print("\nThe real email only lists changes (new/escalated/shifted/weakened/cleared), so it will be")
    print("much quieter than this raw count. Use --dry-run on consecutive runs to see that.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="print the email; no state written, nothing sent")
    ap.add_argument("--backtest", action="store_true")
    ap.add_argument("--run", default=RAW, help="raw outlook file to scan")
    ap.add_argument("--state", default=STATE)
    ap.add_argument("--max-age-hours", type=float, default=14,
                    help="warn instead of scanning when the raw run is older than this")
    ap.add_argument("--morning-only", action="store_true",
                    help="print the 3-day severe email from the latest run; no state written")
    ap.add_argument("--send", action="store_true", help="with --morning-only: also email it (test key)")
    args = ap.parse_args()

    th, districts = load_json(THRESHOLDS), Districts(DISTRICTS)
    if args.backtest:
        return backtest(th, districts)

    run = load_run(args.run)
    state = load_json(args.state) if os.path.exists(args.state) else {}
    if state.get("run_date") == run["run_date"] and not args.dry_run and not args.morning_only:
        print("Run %s already scanned; nothing to do." % run["run_date"])
        return
    age_h = (dt.datetime.now(dt.timezone.utc)
             - dt.datetime.fromisoformat(run["run_date"].replace("Z", "+00:00"))).total_seconds() / 3600
    # --morning-only is a preview or test: it uses the latest run whatever its age (the email names
    # the run's time), rather than sending the "no fresh model run" warning under today's key.
    if age_h > args.max_age_hours and not args.morning_only:
        # The model run failed or is late. Say so loudly: silence must never look like "all quiet".
        subject = "[Front Line] WARNING: no fresh model run (latest is %.0f h old), alerts NOT checked" % age_h
        body = ("The newest raw model run is %s UTC, %.1f hours old, so tonight's scan did not run.\n"
                "Check the 'Daily storm outlook' workflow. Nothing has been checked against your thresholds."
                % (run["run_date"], age_h))
        print(subject + "\n\n" + body)
        if not args.dry_run:
            try:
                send(subject, body)
            except Exception as e:
                print("[email FAILED: %s]" % e, file=sys.stderr)
            try:  # the morning email must not go quiet just because the run is late
                import morning_email
                print("[morning email] " + morning_email.send(
                    "3-day severe watch: NO fresh model run, nothing checked", body, morning_email.daily_key() + "/stale"))
            except Exception as e:
                print("[morning email FAILED: %s]" % e, file=sys.stderr)
        return
    published = load_json(PUBLISHED) if os.path.exists(PUBLISHED) else None
    try:  # heatwave + snow need outside data; if it fails the rest of the scan still runs
        import extra_hazards
        extra_note = extra_hazards.augment_run(run, th, key=os.environ.get("OPENMETEO_KEY", ""))
    except Exception as e:
        extra_note = "heat+snow SKIPPED (%s)" % e
    print("[extra hazards] " + extra_note)
    try:  # tropical cyclone / low; no Base44 token just means the cyclone rules stay idle
        import tropical
        tc_note = tropical.augment_run(run)
    except Exception as e:
        tc_note = "tropical SKIPPED (%s)" % e
    print("[tropical] " + tc_note)
    try:  # region-relative bars; a bad regions file must not silently revert to national ones
        regions = Regions.load()
        print("[regions] %d climate regions loaded, default %s" % (len(regions.regions), regions.default))
    except Exception as e:
        print("[regions] FAILED to load (%s) — refusing to scan on national bars instead" % e,
              file=sys.stderr)
        raise
    report, new_state = scan(run, th, state, districts, published, regions)
    rescan = lambda r2, t2: scan(r2, t2, state, districts, published, regions)[0]
    if args.morning_only:
        return morning(run, th, report, districts, [extra_note, tc_note], "test" if args.send else None, rescan)
    live = not args.dry_run
    pub_note = ""
    if published and published.get("run_date") != run["run_date"]:
        pub_note = " WARNING: your published map is from model run %s but the raw run is %s, so storm detections may be stale." % (
            published.get("run_date"), run["run_date"])
    note = ("TEST (dry run, nothing sent or saved)" + pub_note if args.dry_run else
            "LIVE scan. Shadow mode: this goes only to you, nothing is published to subscribers." + pub_note)
    subject, body = compose_email(run, th, report, note)
    print(subject + "\n\n" + body)
    if live:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(args.state, "w") as f:
            json.dump(new_state, f, indent=1)
        with open(LAST_EMAIL, "w") as f:
            f.write(subject + "\n\n" + body + "\n")
        try:  # proposed postcode alerts for the tab; suggestions only, never sent anywhere
            import proposals
            pcs = os.path.join(ROOT, "data", "postcodes", "postcodes.json")
            if os.path.exists(pcs):
                n = len(proposals.write_proposals(os.path.join(STATE_DIR, "proposals.json"), run["run_date"],
                                                  report["events"], th, pcs)["proposals"])
                print("[proposals] wrote %d" % n)
        except Exception as e:
            print("[proposals FAILED: %s]" % e, file=sys.stderr)
        try:
            sent = send(subject, body)
            print("\n[email %s]" % ("sent" if sent else "not configured: saved to last_email.txt only"))
        except Exception as e:  # a mail failure must never fail the build
            print("\n[email FAILED: %s]" % e, file=sys.stderr)
    morning(run, th, report, districts, [extra_note, tc_note], "daily" if live else None, rescan)


def fine_for_morning(run, th, rescan):
    """Our own ECMWF grids (fine_grid.py) for the morning email: the run with its wind, hail, gust
    and rain refined over each point's box, the morning rules, the morning's events, and the grids
    for drawing. Returns (run, th, events, fine, note); on any failure the inputs come back as they
    were, with the reason in the note, and the email goes out on the outlook's boxes."""
    try:
        import numpy as np
        import fine_grid
        import fine_areas
        from scipy.spatial import cKDTree
        wait_until = time.time() + (900 if os.environ.get("GITHUB_ACTIONS") == "true" else 0)
        while True:  # the 0.25 deg run reaches the bucket ~3:58 am AWST; the outlook ~4:05
            mrun = fine_grid.latest_run(cache_dir=os.environ.get("MODEL_CACHE_DIR"))
            fresh = mrun and (dt.datetime.now(dt.timezone.utc) - mrun.run).total_seconds() < 20 * 3600
            if fresh or time.time() > wait_until:
                break
            time.sleep(60)
        if not mrun:
            return run, th, None, None, "fine grid SKIPPED (no complete ECMWF run in the last 40 h)"
        tree = cKDTree([(p["lat"], p["lon"]) for p in run["points"]])
        trop = np.array([bool(p.get("tropical")) for p in run["points"]])

        def strict_of(lats, lons):
            LA, LO = np.meshgrid(lats, lons, indexing="ij")
            dist, idx = tree.query(np.column_stack([LA.ravel(), LO.ravel()]))
            return (trop[idx] & (dist < 0.75)).reshape(LA.shape)

        fine = fine_areas.FineDays(mrun, run["dates"][:3], th.get("fine"), strict_of=strict_of)
        if not fine.dates:
            return run, th, None, None, "fine grid SKIPPED (%s does not cover these days)" % mrun.label
        import morning_email
        run_m = fine_areas.patch_run(run, fine, morning_email._grid_step(run))
        run_m["fine_key"] = mrun.key
        th_m = fine_areas.morning_rules(th)
        events = rescan(run_m, th_m)["events"]
        return run_m, th_m, events, fine, "shapes, wind, hail and rain from %s" % mrun.label
    except Exception as e:
        return run, th, None, None, "fine grid SKIPPED (%s: %s)" % (type(e).__name__, e)


def morning(run, th, report, districts, notes, mode, rescan=None):
    """The 3-day severe email (pipeline/morning_email.py). mode: 'daily' sends once per AWST date,
    'test' sends under a one-off key, None only prints. Never raises into the scan."""
    try:
        import morning_email
        fine, events = None, report["events"]
        if rescan and os.environ.get("MORNING_FINE", "1") != "0":
            run, th, ev2, fine, note = fine_for_morning(run, th, rescan)
            print("[fine] " + note)
            notes = list(notes) + [note]
            if ev2 is not None:
                events = ev2
        subject, body = morning_email.compose(run, th, events, districts, notes, fine=fine)
        # This repo is public and so are its Actions logs: in CI only the subject goes to the log.
        shown = subject if os.environ.get("GITHUB_ACTIONS") == "true" else subject + "\n\n" + body
        print("\n" + "=" * 72 + "\n" + shown)
        if mode:
            key = morning_email.daily_key() if mode == "daily" else "morning-severe-test/" + dt.datetime.now(
                dt.timezone.utc).strftime("%Y%m%dT%H%M%S")
            print("\n[morning email] " + morning_email.send(subject, body, key))
    except Exception as e:
        print("[morning email FAILED: %s]" % e, file=sys.stderr)


if __name__ == "__main__":
    main()
