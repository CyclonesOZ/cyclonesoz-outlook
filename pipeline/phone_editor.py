#!/usr/bin/env python3
"""The GitHub side of the outlook editor in the CyclonesOZ admin app (cyclonesoz.com.au/hq/outlook).

Josh, 5 Dec 2026: "We need the Severe Storm Outlook editor on the app as well. I need to be able to
edit that and send that off." He chose to publish through GitHub so it works with the Mac off.

Run by .github/workflows/phone-editor.yml, never on the Mac. Two jobs:

  python3 pipeline/phone_editor.py state
      Writes docs/archive/manual/editor-state.json: what the phone editor opens on. The same
      starting map the Mac's edit room shows (the last published edit carried onto the newest
      model run), the model's own categories, and the squares to review. About 170 KB, a fraction of
      what the Mac editor loads (the 10.5 MB finer run).

  python3 pipeline/phone_editor.py publish        (env EDIT, BY, REQUEST_ID)
      Publishes the phone's edit exactly as the edit room's Publish does: the same build, the same
      checks, the same files. EDIT is the edit as gzip + base64 JSON:
        {"base_run": "...Z", "points": [[lat, lon], ...], "dates": {"YYYY-MM-DD": {"scale": "fine"|"coarse", "cat": "0123..."}}}
      ("cat" is one digit 0-4 per square, in the order of "points"). It is checked strictly before
      anything else reads it. A problem is printed as a GitHub error annotation titled "problem",
      which the admin app reads back, and nothing is written.

ONE SET OF RULES. The build, the checks, the review flags and the matching of squares onto a newer
model run are not copied here: they are imported from editroom/server.py and
pipeline/manual_compose.py, so a phone publish and a Mac publish can never disagree. Importing
server.py only defines its functions; its server starts only when it is run as a program.

The workflow commits what this writes and pushes; on a lost push race it starts again from a fresh
main, as the edit room does. Standard library only.
"""
import base64
import datetime as dt
import importlib.util
import json
import os
import re
import sys
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_REL = "docs/archive/manual/editor-state.json"
MSG_PATH = os.environ.get("PHONE_EDITOR_MSG", "/tmp/phone-editor-commit.txt")
MAX_EDIT_B64 = 65535                 # GitHub's limit on a workflow_dispatch's inputs
MAX_EDIT_JSON = 2_000_000
MAX_POINTS = 20000


def problem(msg):
    """A blocking problem: shown in the admin app, nothing published."""
    print("::error title=problem::%s" % msg.replace("\n", " ").replace("%", "%25")[:900])
    sys.exit(2)


def edit_room():
    """editroom/server.py as a module, pinned to live mode and quiet (it logs to a file on the Mac)."""
    spec = importlib.util.spec_from_file_location("edit_room_server", os.path.join(ROOT, "editroom", "server.py"))
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)
    if os.path.realpath(srv.REPO) != os.path.realpath(ROOT):
        sys.exit("phone_editor: the edit room code resolved its data to %s, not this checkout" % srv.REPO)
    srv.mode = lambda: "live"                    # the day-1 check always blocks here
    srv.log = lambda msg: print("edit room: %s" % msg)
    return srv


def awst(iso=None):
    t = dt.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ") if iso else dt.datetime.utcnow()
    return t + dt.timedelta(hours=8)


# ---------------------------------------------------------------- editor state -------------
def state_doc(srv, m, raw, edits):
    cats, raw_cats, info = m.edited_cats(raw, edits)
    review = srv.review_flags(m, raw, edits, cats, raw_cats, info)
    digits = lambda grid: ["".join(str(int(c)) for c in row) for row in grid]
    return {
        "v": 1,
        "generated_at": dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "base_run": raw.get("run_date"),
        "model": raw.get("model"),
        "grid_step": raw.get("grid_step"),
        "fine_days": m.FINE_DAYS,
        "dates": m.run_dates(raw),
        "days": raw.get("days"),
        "points": [[p["lat"], p["lon"]] for p in raw["points"]],
        "start": digits(cats),
        "model_cats": digits(raw_cats),
        "info": info,
        "review": review,
        "edits_published_at": (edits or {}).get("published_at"),
        "edits_base_run": (edits or {}).get("base_run"),
        "edits_published_from": (edits or {}).get("published_from") or "edit room",
    }


def write_state(srv, m, edits=None):
    raw = srv.dense_run()[0]
    if edits is None:
        edits = srv.current_edits()
    doc = state_doc(srv, m, raw, edits)
    m.write_json_atomic(os.path.join(ROOT, STATE_REL), doc)
    return doc


def cmd_state():
    srv = edit_room()
    m = srv.mc()
    doc = write_state(srv, m)
    with open(MSG_PATH, "w") as f:
        f.write("Editor state for the admin app (model run %s)\n" % doc["base_run"])
    print("editor state written: run %s, edit of %s, review %s" % (
        doc["base_run"], doc["edits_published_at"], [len(r) for r in doc["review"]]))


# ---------------------------------------------------------------- publish -------------------
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
RUN = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
CAT = re.compile(r"^[0-4]+$")
REQ = re.compile(r"^[a-z0-9-]{8,40}$")
BY = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}$")


def read_edit(b64):
    """The phone's edit, checked field by field. Anything off is a problem, never a guess."""
    if not b64 or len(b64) > MAX_EDIT_B64 or not re.fullmatch(r"[A-Za-z0-9+/=]+", b64):
        problem("The edit didn't arrive whole. Publish again from the app.")
    try:
        z = zlib.decompressobj(16 + zlib.MAX_WBITS)      # gzip, read no further than the limit
        raw = z.decompress(base64.b64decode(b64, validate=True), MAX_EDIT_JSON)
        if z.unconsumed_tail:
            problem("The edit is too large.")
        body = json.loads(raw)
    except Exception:
        problem("The edit couldn't be read. Publish again from the app.")
    if not isinstance(body, dict):
        problem("The edit couldn't be read.")
    base_run = body.get("base_run")
    pts = body.get("points")
    dates = body.get("dates")
    if not isinstance(base_run, str) or not RUN.match(base_run):
        problem("The edit has no model run on it.")
    if not isinstance(pts, list) or not (100 <= len(pts) <= MAX_POINTS):
        problem("The edit's squares are missing.")
    points = []
    for p in pts:
        if not (isinstance(p, list) and len(p) == 2 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in p)):
            problem("The edit's squares are malformed.")
        lat, lon = float(p[0]), float(p[1])
        if not (-60 <= lat <= 5 and 90 <= lon <= 180):
            problem("A square in the edit is outside Australia.")
        points.append([lat, lon])
    if not isinstance(dates, dict) or not (1 <= len(dates) <= 10):
        problem("The edit has no days in it.")
    out = {}
    for d, e in dates.items():
        if not (isinstance(d, str) and DATE.match(d) and isinstance(e, dict)):
            problem("A day in the edit is malformed.")
        if e.get("scale") not in ("fine", "coarse"):
            problem("A day in the edit has no scale.")
        cat = e.get("cat")
        if not (isinstance(cat, str) and CAT.match(cat)):
            problem("A day in the edit has a category other than none, TSTM, MRGL, MDT or HIGH.")
        if len(cat) != len(points):
            problem("A day in the edit doesn't cover every square.")
        # a coarse day (5-8) keeps full categories, as the Mac editor does: 1-3 all show as
        # "chance of storm" and 4 as "chance of severe storm" (manual_compose.coarse_class)
        out[d] = {"scale": e["scale"], "cat": [int(c) for c in cat]}
    return {"base_run": base_run, "points": points, "dates": out}


def cmd_publish():
    req = os.environ.get("REQUEST_ID", "")
    by = os.environ.get("BY", "")
    if not REQ.match(req):
        problem("The publish request has no id.")
    if by and not BY.match(by):
        problem("The publish request's sender is malformed.")
    body = read_edit(os.environ.get("EDIT", ""))

    srv = edit_room()
    m = srv.mc()
    raw = srv.dense_run()[0]
    pts = srv.editor_points(m, body, raw)
    if pts is None:
        problem("A newer model run has landed and this edit can't be matched to it. Reopen the editor and publish again.")
    run = raw.get("run_date")
    now = dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    out, fo, rep, raw, edits = srv.build(body["dates"], published_at=now, points=pts)
    edits["published_from"] = "admin app"
    problems, warnings = srv.run_checks(out, raw, fo)
    for w in warnings:
        print("::warning title=warning::%s" % w)
    if problems:
        for p in problems[:-1]:
            print("::error title=problem::%s" % p)
        problem(problems[-1])

    docs = os.path.join(ROOT, "docs")
    day1 = out["dates"][0]
    m.write_json_atomic(os.path.join(docs, "outlook.json"), out)
    if fo:
        m.write_frames(os.path.join(docs, "archive", "frames"), fo)
    m.write_json_atomic(os.path.join(docs, "archive", "manual", "edits.json"), edits)
    m.write_json_atomic(os.path.join(docs, "archive", day1 + ".json"), out)
    write_state(srv, m, edits)

    changed = [x["changed"] for x in rep["days"]]
    local = awst().strftime("%-d %b %H:%M AWST")
    newer = body["base_run"] != run
    with open(MSG_PATH, "w") as f:
        f.write("Publish edited outlook (%s, admin app)\n\nPublished from the admin app on model run %s%s by %s, "
                "request %s. Squares changed from the model by day: %s.\n" % (
                    local, run, " (edited on %s)" % body["base_run"] if newer else "", by or "an admin", req,
                    ", ".join(str(c) for c in changed)))
    print("published_at %s on run %s, changed per day %s" % (now, run, changed))
    if newer:
        print("::notice title=newer run::Published onto the newer model run %s; the edit was made on %s." % (run, body["base_run"]))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "state":
        cmd_state()
    elif cmd == "publish":
        cmd_publish()
    else:
        sys.exit(__doc__)
