#!/usr/bin/env python3
"""CyclonesOZ outlook edit room: the local server behind http://localhost:8417/

Runs on Josh's Mac (LaunchAgent au.com.cyclonesoz.edit-room, so the bookmark always works). It
serves the editor (editor.html), hands it the fresh raw model run and the last published edit, and
builds the draft preview and the published files with pipeline/manual_compose.py -- the same code
the nightly pipeline uses, so what the editor previews is what gets published.

It works on its own clone of the outlook repo (~/.cyclonesoz/edit-room/repo), refreshed from
GitHub whenever the editor loads, so it never touches a working copy anyone is editing.

ITS CODE IS NOT TAKEN FROM THAT CLONE (3 Dec 2026, launch security audit). The clone follows main,
and main takes commits from a GitHub job that holds a write token, so running code from it would let
anything that gets into that job run on this Mac as Josh. This server, the editor page and
pipeline/manual_compose.py run from a fixed copy in ~/.cyclonesoz/edit-room/code, which changes only
when someone runs editroom/install.sh by hand, after it shows them what changed. The clone is data
only: the outlook files it reads and the commits Publish pushes. When GitHub has newer edit room code
the editor says so, and it keeps running the installed copy.

LIVE (from 8 Oct 2026): "Publish" checks the outlook, commits it to main from the managed clone
(docs/outlook.json, the frames, the edit itself in docs/archive/manual/edits.json and today's archive
copy) and pushes, using the Mac's existing GitHub login; the editor then watches the public site
until it serves the new file. That one file feeds the website, Front Line, Broadcast, the app map
and member summaries. Creating the file ~/.cyclonesoz/edit-room/SANDBOX_MODE switches back to sandbox mode, where
Publish only writes to ~/.cyclonesoz/edit-room/sandbox/ (viewable at /sandbox/).

Only listens on 127.0.0.1, checks the Host header (so another website can't reach it through DNS
tricks) and needs a custom header on every POST (so another website can't post to it from a
browser). Standard library only: macOS's bundled python3 (3.9) runs it.
"""
import datetime as dt
import http.server
import importlib
import json
import os
import posixpath
import re
import socketserver
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse

PORT = 8417
HOME = os.path.expanduser("~")
BASE = os.path.join(HOME, ".cyclonesoz", "edit-room")
MANAGED_CLONE = os.path.join(BASE, "repo")
SANDBOX = os.path.join(BASE, "sandbox")
INSTALLED_CODE = os.path.join(BASE, "code")      # put there by hand with editroom/install.sh
HERE = os.path.dirname(os.path.abspath(__file__))
CODE = os.path.dirname(HERE)                     # the copy this server's own code comes from
# The data: the installed copy works on the managed clone (synced from GitHub); a development
# checkout works on itself and never syncs.
REPO = MANAGED_CLONE if os.path.realpath(CODE) == os.path.realpath(INSTALLED_CODE) else CODE
DOCS = os.path.join(REPO, "docs")
# the edit room's own code, compared with the clone's copy so the editor can say an update is waiting
CODE_FILES = ("editroom/server.py", "editroom/editor.html", "editroom/install.sh", "pipeline/manual_compose.py")
LOG = os.path.join(BASE, "server.log")
SYNC_EVERY_S = 60
LIVE_URL = "https://cyclonesoz.github.io/cyclonesoz-outlook/"
AUTHOR = ("Josh Toohey", "josh@cyclonesoz.com.au")


def mode():
    # a FILE named SANDBOX_MODE (macOS names ignore case, so it must not collide with sandbox/)
    return "sandbox" if os.path.isfile(os.path.join(BASE, "SANDBOX_MODE")) else "live"
ALLOWED_HOSTS = {"localhost:%d" % PORT, "127.0.0.1:%d" % PORT}

_lock = threading.Lock()
_last_sync = 0.0
_preview = {}          # published path -> bytes, for the draft preview
_patch_notes = []


def log(msg):
    os.makedirs(BASE, exist_ok=True)
    line = "%s %s\n" % (dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    with open(LOG, "a") as f:
        f.write(line)


def mc():
    """pipeline/manual_compose.py from the code copy this server runs from (never from the synced
    clone, see the top of this file). Reloaded so a development checkout picks up an edit."""
    p = os.path.join(CODE, "pipeline")
    if p not in sys.path:
        sys.path.insert(0, p)
    import manual_compose
    return importlib.reload(manual_compose)


def awst_today():
    return (dt.datetime.utcnow() + dt.timedelta(hours=8)).date().isoformat()


# ---------------------------------------------------------------- repo ----------------------
def code_behind():
    """The edit room's own files that differ between the clone (GitHub) and the installed copy."""
    if os.path.realpath(REPO) == os.path.realpath(CODE):
        return []
    out = []
    for rel in CODE_FILES:
        try:
            with open(os.path.join(CODE, rel), "rb") as a, open(os.path.join(REPO, rel), "rb") as b:
                if a.read() != b.read():
                    out.append(rel)
        except OSError:
            out.append(rel)
    return out


def sync_repo(force=False):
    """Brings the managed clone up to date with GitHub. Never touches any other checkout."""
    global _last_sync
    if os.path.realpath(REPO) != os.path.realpath(MANAGED_CLONE):
        return "development checkout (not synced)"
    if not force and time.time() - _last_sync < SYNC_EVERY_S:
        return "synced %ds ago" % int(time.time() - _last_sync)
    try:
        subprocess.run(["git", "-C", REPO, "fetch", "-q", "--depth=1", "origin", "main"],
                       check=True, timeout=90, capture_output=True)
        subprocess.run(["git", "-C", REPO, "reset", "-q", "--hard", "FETCH_HEAD"],
                       check=True, timeout=60, capture_output=True)
        _last_sync = time.time()
        return "synced"
    except Exception as e:
        log("sync failed: %s" % e)
        return "could not reach GitHub (%s) -- showing the last copy" % e.__class__.__name__


def raw_sources():
    """The raw model run and its frames (docs/archive/raw, written by every run since 8 Oct 2026).
    docs/outlook.json is the PUBLISHED outlook now, so it is never used as a stand-in."""
    rd = os.path.join(DOCS, "archive", "raw")
    if not os.path.exists(os.path.join(rd, "outlook.json")):
        raise RuntimeError("the raw model run (docs/archive/raw/outlook.json) is missing")
    return os.path.join(rd, "outlook.json"), os.path.join(rd, "frames"), "raw"


_dense = {}            # the densified raw run, kept until the run changes (building it takes seconds)


def dense_run():
    """(raw run, its frames, the run as JSON bytes) on the finer lattice. The model's own run stays
    on its 0.72 degree lattice (docs/archive/raw); the editor, the preview and the publish all work
    on the lattice pipeline/manual_compose.densify makes from it -- about four times the squares."""
    m = mc()
    raw_path, frames_dir, _ = raw_sources()
    st = os.stat(raw_path)
    key = (raw_path, st.st_mtime_ns, st.st_size, os.stat(frames_dir).st_mtime_ns if os.path.isdir(frames_dir) else 0)
    if _dense.get("key") != key:
        raw, frames = m.densify(m.read_json(raw_path), m.load_frames(frames_dir))
        _dense.clear()
        _dense.update(key=key, raw=raw, frames=frames, bytes=dumps(raw))
    return _dense["raw"], _dense["frames"], _dense["bytes"]


def current_edits():
    """The last published edit: the live one, or the sandbox one in sandbox mode."""
    p = os.path.join(SANDBOX, "edits.json") if mode() == "sandbox" else \
        os.path.join(REPO, "docs", "archive", "manual", "edits.json")
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    return None


def git(*args, timeout=120):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", "-C", REPO] + list(args), check=True, timeout=timeout,
                          capture_output=True, text=True, env=env)


def live_published_at():
    """published_at of the outlook the public site is serving right now (curl, so macOS's own
    certificates are used), or None."""
    try:
        r = subprocess.run(["curl", "-sf", "--max-time", "20", LIVE_URL + "outlook.json?_=%d" % time.time()],
                           capture_output=True, timeout=30)
        return (json.loads(r.stdout).get("manual") or {}).get("published_at") if r.returncode == 0 else None
    except Exception:
        return None


# ---------------------------------------------------------------- review flags --------------
def _sharp(a, b, coarse, m):
    """Two categories far enough apart to matter: either side of the severe line (MRGL), or two
    or more categories apart; on days 5-8, a different coarse class."""
    if coarse:
        return m.coarse_class(a) != m.coarse_class(b)
    return ((a >= 2) != (b >= 2)) or abs(a - b) >= 2


def archived_run(m, base):
    """The model run with run_date == base, from the raw archive (docs/archive/raw/<day-1 date>.json),
    on the finer lattice, or None if it isn't there (pruned, or overwritten by a later run the same
    day)."""
    try:
        d0 = (dt.datetime.strptime(base, "%Y-%m-%dT%H:%M:%SZ") + dt.timedelta(hours=8)).date()
    except (TypeError, ValueError):
        return None
    for d in (d0, d0 - dt.timedelta(days=1)):
        pth = os.path.join(DOCS, "archive", "raw", d.isoformat() + ".json")
        if os.path.exists(pth):
            old = m.read_json(pth)
            if old.get("run_date") == base:
                return m.densify(old)[0]
    return None


def previous_raw(m, edits, raw):
    """{date: [category per current point]} from the model run the last edit was made on, read from
    the raw archive (docs/archive/raw/<day-1 date>.json), or None if it isn't there."""
    base = (edits or {}).get("base_run")
    if not base or base == raw.get("run_date"):
        return None
    old = archived_run(m, base)
    if old is not None:
        idx = {m.pkey(p["lat"], p["lon"]): p for p in old["points"]}
        out = {}
        for j, dd in enumerate(m.run_dates(old)):
            out[dd] = [(idx[m.pkey(p["lat"], p["lon"])]["d"][j]["cat"] if m.pkey(p["lat"], p["lon"]) in idx else None)
                       for p in raw["points"]]
        return out
    return None


def editor_points(m, body, raw):
    """[lat, lon] of each square in the editor's grids, so they can be matched to a run by place.
    Editors since 11 Nov 2026 send them. An older editor tab doesn't, so they are taken from the run
    the tab opened on: the current run when that's the one, else that run from the raw archive, else
    the current run's squares when the grid sizes match and the current run is complete (a run
    missing any model point has fewer squares, so equal sizes mean the same squares in the same
    order). None when the grids can't be placed safely."""
    pts = body.get("points")
    grids = [d.get("cat") or [] for d in (body.get("dates") or {}).values()]
    n = len(grids[0]) if grids else 0
    if pts:
        return [[float(a), float(b)] for a, b in pts] if all(len(g) == len(pts) for g in grids) else None
    cur = [[p["lat"], p["lon"]] for p in raw["points"]]
    if body.get("base_run") == raw.get("run_date"):
        return cur
    old = archived_run(m, body.get("base_run"))
    if old is not None and len(old["points"]) == n:
        return [[p["lat"], p["lon"]] for p in old["points"]]
    try:
        with open(os.path.join(REPO, "data", "grid.json")) as f:
            complete = sum(1 for p in raw["points"] if not p.get("interp")) == len(json.load(f))
    except Exception:
        complete = False
    return cur if complete and n == len(cur) else None


def review_flags(m, raw, edits, cats, raw_cats, info):
    """Per day, the points to look at this morning: where the NEW model run disagrees sharply with
    the carried edit AND has changed its mind since the run that edit was made on. A square where
    the forecaster deliberately overrode the model, and the model still says the same, isn't
    flagged again. With no newer run than the edit, nothing is flagged."""
    if not edits or edits.get("base_run") == raw.get("run_date"):
        return [[] for _ in info]
    prev = previous_raw(m, edits, raw)
    dates = m.run_dates(raw)
    flags = []
    for j, inf in enumerate(info):
        f = []
        if inf["source"] == "edit":
            coarse = j >= m.FINE_DAYS
            old = (prev or {}).get(dates[j])
            for i in range(len(raw["points"])):
                a, b = cats[j][i], raw_cats[j][i]
                if not _sharp(a, b, coarse, m):
                    continue
                if old is not None and old[i] is not None and not _sharp(old[i], b, coarse, m):
                    continue
                f.append(i)
        flags.append(f)
    return flags


# ---------------------------------------------------------------- checks --------------------
SUMMARY_CAT = [None, "TSTM", "MRGL", "MDT", "HIGH"]


def summary_for(rec):
    """The app's member summary for one day (base44/functions/localBrief dayRisk): category from
    cat, the storm line from thunderstorm chance."""
    tp = rec.get("tprob") or 0
    storm = "likely" if tp >= 80 else ("chance" if tp >= 20 else None)
    return SUMMARY_CAT[min(4, int(rec.get("cat") or 0))], storm


def run_checks(out, raw, frames):
    """Blocking problems and warnings for a composed outlook. Publishing live with a stale day 1 is
    blocked: the app reads the first day as "today", so members would get yesterday's risk."""
    problems, warnings = [], []
    if len(out["points"]) != len(raw["points"]):
        problems.append("%d points in the outlook, %d in the model run" % (len(out["points"]), len(raw["points"])))
    nd = len(raw["days"])
    short = sum(1 for p in out["points"] if len(p["d"]) != nd)
    if short:
        problems.append("%d points are missing days" % short)
    dates = out.get("dates") or []
    if dates and dates[0] != awst_today():
        msg = "Day 1 is %s, not today (%s). The overnight model run hasn't landed yet." % (dates[0], awst_today())
        (problems if mode() == "live" else warnings).append(msg)
    # every member's summary (days 1-2, what localBrief reads) must agree with the map
    bad = []
    for p in out["points"]:
        for j in range(min(2, len(p["d"]))):
            r = p["d"][j]
            cat, storm = summary_for(r)
            c = int(r.get("cat") or 0)
            if (c >= 1 and storm is None) or (c == 0 and storm is not None) or \
               (r.get("hail") or 0) > c or (c < 2 and (r.get("wind") or 0) > 0):
                bad.append("%.2f,%.2f day %d" % (p["lat"], p["lon"], j + 1))
    if bad:
        problems.append("%d member summaries would disagree with the map: %s" % (len(bad), ", ".join(bad[:8]) + (" ..." if len(bad) > 8 else "")))
    return problems, warnings


# ---------------------------------------------------------------- compose -------------------
def build(edit_dates, published_at=None, points=None):
    """Composes the raw run with the editor's grids, matched to it square by square by place
    (points: [lat, lon] per grid entry; default the current run's squares). An edit made on an
    older run is laid over the newest one exactly as the overnight carry-forward would: by date,
    with a date that has moved from the coarse to the full scale re-based on the new run.
    Returns (out, frames, report, raw, edits)."""
    m = mc()
    raw, frames, _ = dense_run()
    edits = {"version": 1, "grid_step": raw.get("grid_step"),
             "points": points or [[p["lat"], p["lon"]] for p in raw["points"]],
             "base_run": raw.get("run_date"), "published_at": published_at, "dates": edit_dates}
    out, fo, rep = m.compose(raw, frames, edits, published_at=published_at)
    return out, fo, rep, raw, edits


def sandbox_carry_forward():
    """What the nightly pipeline will do once manual mode is live, done for the sandbox: when a
    newer model run has landed than the sandbox outlook was built on, lay the last sandbox publish
    over it (passed day dropped, new day 8 from the model)."""
    edits = current_edits()
    sp = os.path.join(SANDBOX, "outlook.json")
    if not edits or not os.path.exists(sp):
        return
    m = mc()
    raw_path, frames_dir, _ = raw_sources()
    raw = m.read_json(raw_path)
    with open(sp) as f:
        if json.load(f).get("run_date") == raw.get("run_date"):
            return
    with _lock:
        # fine=False, as the overnight run: only a Publish writes the finer squares
        out, fo, rep = m.compose(raw, m.load_frames(frames_dir), edits, fine=False)
        m.write_json_atomic(sp, out)
        if fo:
            m.write_frames(os.path.join(SANDBOX, "frames"), fo)
    log("sandbox carried forward onto %s: %s" % (raw.get("run_date"), m.summary_line(rep)))


def dumps(o):
    return json.dumps(o, separators=(",", ":"), ensure_ascii=False).encode()


# ---------------------------------------------------------------- model viewer data ---------
# The model viewer's fields (SCP, SHIP, SWEAT...) live in a public bucket that only lets the
# website's own origins read it from a browser. The editor is on 127.0.0.1, so this server fetches
# them and hands them on: the browser asks here, never at the bucket. Only the run list, a run's
# manifest and its ECMWF field frames can be asked for.
MODELS_URL = "https://models.cyclonesoz.com"
MODEL_PATH = re.compile(r"^(index\.json|ifs-0p(?:1|25)/\d{10}/(?:manifest\.json|[a-z0-9]+/\d{3}\.png(?:\?g=\d+x\d+)?))$")
_models = {}           # path -> (fetched at, bytes)
MODELS_KEEP = 400      # frames kept; a day's worth of three fields at 0.1 deg is a few dozen


def gate_key():
    """Our server key for the model data gate, from ~/.cyclonesoz/models.env (MODEL_GATE_KEY)."""
    try:
        with open(os.path.expanduser("~/.cyclonesoz/models.env")) as f:
            for line in f:
                if line.startswith("MODEL_GATE_KEY="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return ""


def model_file(rel):
    """(body, content type) for a model-viewer file, or None if the bucket won't give it."""
    hit = _models.get(rel)
    is_json = rel.split("?")[0].endswith(".json")
    if hit and (not is_json or time.time() - hit[0] < 60):     # frames never change; run lists do
        return hit[1], ("application/json" if is_json else "image/png")
    # The paid fields need our server key since models.cyclonesoz.com went behind
    # the gate (Josh, 10 Nov 2026: "close the back door"; cyclonesoz repo,
    # workers/model-gate). Handed to curl on stdin so it never shows in `ps`.
    key = gate_key()
    r = subprocess.run(["curl", "-sf", "--max-time", "30", "-H", "@-", MODELS_URL + "/" + rel],
                       input=(f"X-Gate-Key: {key}\n" if key else "").encode(),
                       capture_output=True, timeout=45)
    if r.returncode != 0 or not r.stdout:
        return None
    if len(_models) >= MODELS_KEEP:
        for k in sorted(_models, key=lambda k: _models[k][0])[:MODELS_KEEP // 4]:
            del _models[k]
    _models[rel] = (time.time(), r.stdout)
    return r.stdout, ("application/json" if is_json else "image/png")


# ---------------------------------------------------------------- viewer patches ------------
PATCHES = [
    # open on the Daily view and on the editor's day, not the 3-hourly default
    ("var viewMode='hourly'", "var viewMode=(window.__ER_VIEW||'hourly')", "start view"),
    ("selDay=0,LAND=null", "selDay=(window.__ER_DAY||0),LAND=null", "start day"),
    # hand the drawn shapes to the editor, tagged with their tier, for the smoothed-away check
    ("out.push({geo:clipped,style:", "out.push({t:sp.t,geo:clipped,style:", "tier tags"),
    ("featureCache[key]=out;", "featureCache[key]=out; try{(window.__ERF=window.__ERF||{})[key]=out;}catch(e){}", "shape hand-off"),
]
TAIL_ANCHOR = "\n})();\n</script>"
TAIL_HOOK = ("\n  window.__ERshowDay=function(d){ selDay=d; if(viewMode!=='daily') setView('daily'); "
             "buildDayStrip(); showDay(d); };"
             "\n  window.__ERsetView=function(v){ setView(v); };")
# the preview pane is narrow: drop the public page's sidebar (its controls are the editor's job
# there) so the two map panels get the width. Layout only -- the drawing code is untouched.
HEAD_CSS = "<style>:root{--sbw:0px!important}#topbar{display:none!important}</style>\n</head>"
HEAD_HOOK = ("<head>\n<script>(function(){var q=new URLSearchParams(location.search);"
             "window.__ER_VIEW=q.get('view')||'daily';window.__ER_DAY=+(q.get('day')||0);})();</script>")


def patched_viewer():
    """The public page, with small hooks for the preview. Its drawing code is untouched."""
    global _patch_notes
    with open(os.path.join(DOCS, "index.html")) as f:
        html = f.read()
    notes = []
    for old, new, name in PATCHES:
        if html.count(old) == 1:
            html = html.replace(old, new)
        else:
            notes.append(name)
    if html.count(TAIL_ANCHOR) >= 1:
        i = html.rindex(TAIL_ANCHOR)
        html = html[:i] + TAIL_HOOK + html[i:]
    else:
        notes.append("day switching")
    html = html.replace("<head>", HEAD_HOOK, 1)
    html = html.replace("</head>", HEAD_CSS, 1)
    _patch_notes = notes
    return html.encode()


# ---------------------------------------------------------------- HTTP ----------------------
class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "EditRoom/1"

    def log_message(self, fmt, *args):
        pass

    def _host_ok(self):
        return (self.headers.get("Host") or "") in ALLOWED_HOSTS

    def _send(self, code, body, ctype="application/json", cache=False):
        if isinstance(body, (dict, list)):
            body = dumps(body)
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=300" if cache else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, ctype=None):
        if not os.path.isfile(path):
            return self._send(404, {"error": "not found"})
        if ctype is None:
            ctype = {".html": "text/html; charset=utf-8", ".json": "application/json",
                     ".js": "text/javascript", ".css": "text/css", ".png": "image/png",
                     ".svg": "image/svg+xml"}.get(os.path.splitext(path)[1], "application/octet-stream")
        with open(path, "rb") as f:
            self._send(200, f.read(), ctype)

    def _docs_file(self, rel):
        rel = posixpath.normpath(rel).lstrip("/")
        if rel.startswith("..") or "/../" in rel:
            return self._send(400, {"error": "bad path"})
        return self._file(os.path.join(DOCS, rel))

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden host"})
        url = urllib.parse.urlparse(self.path)
        p = url.path
        q = urllib.parse.parse_qs(url.query)
        try:
            if p in ("/", "/index.html"):
                return self._file(os.path.join(HERE, "editor.html"))
            if p == "/api/state":
                return self._state(force="refresh" in q)
            if p == "/api/live":
                want = (q.get("published_at") or [""])[0]
                got = live_published_at()
                return self._send(200, {"live": bool(want) and got == want, "serving": got})
            if p == "/data/raw.json":
                return self._send(200, dense_run()[2])
            if p in ("/data/coastline.geo.json", "/data/states.geo.json"):
                return self._file(os.path.join(DOCS, p.split("/")[-1]))
            if p == "/data/towns.json":                  # the website's town list (name, lat, lon, tier): data, from the clone
                return self._file(os.path.join(REPO, "editroom", "towns.json"))
            if p.startswith("/models/"):
                rel = p[len("/models/"):] + (("?" + url.query) if url.query else "")
                if not MODEL_PATH.match(rel):
                    return self._send(404, {"error": "not a model file"})
                got = model_file(rel)
                if not got:
                    return self._send(502, {"error": "the model viewer's data could not be reached"})
                return self._send(200, got[0], got[1], cache=not rel.endswith(".json"))
            if p.startswith("/preview/") or p.startswith("/sandbox/"):
                return self._viewer_file(p)
            return self._send(404, {"error": "not found"})
        except Exception as e:
            log("GET %s failed: %s" % (p, traceback.format_exc()))
            return self._send(500, {"error": str(e)})

    def _viewer_file(self, p):
        kind, rel = p.split("/", 2)[1], (p.split("/", 2)[2] if p.count("/") >= 2 else "")
        if rel in ("", "index.html"):
            if kind == "preview":
                return self._send(200, patched_viewer(), "text/html; charset=utf-8")
            return self._file(os.path.join(DOCS, "index.html"))
        if rel == "archive/index.json":                  # no past-run picker in the preview
            return self._send(200, b"[]")
        raw_path, frames_dir, _ = raw_sources()
        if rel == "archive/frames/index.json":
            return self._file(os.path.join(frames_dir, "index.json"))
        if rel == "outlook.json" or rel.startswith("archive/frames/d"):
            key = "outlook.json" if rel == "outlook.json" else rel.split("/")[-1]
            if kind == "preview":
                if key in _preview:
                    return self._send(200, _preview[key])
            else:
                sandbox_carry_forward()
                sp = os.path.join(SANDBOX, key if key == "outlook.json" else os.path.join("frames", key))
                if os.path.exists(sp):
                    return self._file(sp)
            return self._file(raw_path if key == "outlook.json" else os.path.join(frames_dir, key))
        return self._docs_file(rel)

    def _state(self, force=False):
        with _lock:
            sync_note = sync_repo(force=force)
        m = mc()
        raw_kind = raw_sources()[2]
        raw = dense_run()[0]
        edits = current_edits()
        cats, raw_cats, info = m.edited_cats(raw, edits)
        review = review_flags(m, raw, edits, cats, raw_cats, info)
        self._send(200, {
            "mode": mode(),
            "live_url": LIVE_URL,
            "base_run": raw.get("run_date"),
            "model": raw.get("model"),
            "dates": m.run_dates(raw),
            "days": raw.get("days"),
            "today": awst_today(),
            "start": cats,
            "info": info,
            "review": review,
            "edits_published_at": (edits or {}).get("published_at"),
            "edits_base_run": (edits or {}).get("base_run"),
            "raw_source": raw_kind,
            "sync": sync_note,
            "code_update": code_behind(),
            "preview_notes": _patch_notes,
        })

    def do_POST(self):
        if not self._host_ok() or self.headers.get("X-Edit-Room") != "1":
            return self._send(403, {"error": "forbidden"})
        p = urllib.parse.urlparse(self.path).path
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            if p == "/api/preview":
                return self._preview_post(body)
            if p == "/api/publish":
                return self._publish(body)
            return self._send(404, {"error": "not found"})
        except Exception as e:
            log("POST %s failed: %s" % (p, traceback.format_exc()))
            return self._send(500, {"error": str(e)})

    def _resolve(self, body):
        """(square positions for the editor's grids, note) -- the note says when the grids are being
        laid onto a newer run than the tab opened on. Sends a 409 and returns None when they can't
        be placed on it safely."""
        m = mc()
        raw = dense_run()[0]
        pts = editor_points(m, body, raw)
        if pts is None:
            self._send(409, {"error": "A newer model run has landed and this editor tab can't be matched to it. "
                                      "Reload, then Restore your edits.", "run_date": raw.get("run_date")})
            return None
        note = None
        if body.get("base_run") != raw.get("run_date"):
            at = (dt.datetime.strptime(raw["run_date"], "%Y-%m-%dT%H:%M:%SZ") + dt.timedelta(hours=8)).strftime("%-I:%M %p %-d %b")
            note = ("A newer model run landed (%s) since this tab opened. Your categories will be laid onto it the "
                    "way the overnight run carries them forward. Reload afterwards to see its numbers." % at)
        return pts, note

    def _preview_post(self, body):
        global _preview
        res = self._resolve(body)
        if res is None:
            return
        out, fo, rep, raw, _ = build(body.get("dates") or {}, points=res[0])
        pv = {"outlook.json": dumps(out)}
        for n, fd in (fo or {}).items():
            pv["d%d.json" % int(n)] = dumps(fd)
        _preview = pv
        problems, warnings = run_checks(out, raw, fo)
        if res[1]:
            warnings.insert(0, res[1])
        return self._send(200, {"ok": True, "report": rep, "problems": problems, "warnings": warnings,
                                "run_date": raw.get("run_date"), "newer_run": bool(res[1])})

    def _publish(self, body):
        if mode() == "live":
            return self._publish_live(body)
        res = self._resolve(body)
        if res is None:
            return
        now = dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        out, fo, rep, raw, edits = build(body.get("dates") or {}, published_at=now, points=res[0])
        problems, warnings = run_checks(out, raw, fo)
        if problems:
            return self._send(422, {"ok": False, "problems": problems, "warnings": warnings})
        m = mc()
        os.makedirs(os.path.join(SANDBOX, "frames"), exist_ok=True)
        m.write_json_atomic(os.path.join(SANDBOX, "outlook.json"), out)
        if fo:
            m.write_frames(os.path.join(SANDBOX, "frames"), fo)
        m.write_json_atomic(os.path.join(SANDBOX, "edits.json"), edits)
        changed = [x["changed"] for x in rep["days"]]
        log("sandbox publish: base %s, changed per day %s" % (raw.get("run_date"), changed))
        return self._send(200, {"ok": True, "mode": "sandbox", "published_at": now, "report": rep,
                                "warnings": warnings, "url": "/sandbox/", "run_date": raw.get("run_date"),
                                "newer_run": bool(res[1])})


    def _publish_live(self, body):
        """Commit the outlook to main and push. Starts from a fresh copy of main each attempt, so a
        push that loses a race (e.g. with the nightly run) is rebuilt on top of whatever landed."""
        if os.path.realpath(REPO) != os.path.realpath(MANAGED_CLONE):
            return self._send(400, {"ok": False, "problems": ["Live publishing only runs from the edit room's own copy (%s)." % MANAGED_CLONE]})
        m = mc()
        with _lock:
            last = ""
            for attempt in range(3):
                note = sync_repo(force=True)
                if note != "synced":
                    return self._send(503, {"ok": False, "problems": ["Couldn't reach GitHub to publish: " + note]})
                m = mc()
                res = self._resolve(body)
                if res is None:
                    return
                run = dense_run()[0].get("run_date")
                now = dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
                out, fo, rep, raw, edits = build(body.get("dates") or {}, published_at=now, points=res[0])
                problems, warnings = run_checks(out, raw, fo)
                if problems:
                    return self._send(422, {"ok": False, "problems": problems, "warnings": warnings})
                day1 = out["dates"][0]
                m.write_json_atomic(os.path.join(DOCS, "outlook.json"), out)
                if fo:
                    m.write_frames(os.path.join(DOCS, "archive", "frames"), fo)
                m.write_json_atomic(os.path.join(DOCS, "archive", "manual", "edits.json"), edits)
                m.write_json_atomic(os.path.join(DOCS, "archive", day1 + ".json"), out)
                changed = [x["changed"] for x in rep["days"]]
                local = (dt.datetime.utcnow() + dt.timedelta(hours=8)).strftime("%-d %b %H:%M AWST")
                try:
                    git("add", "docs/outlook.json", "docs/archive/frames", "docs/archive/manual", "docs/archive/%s.json" % day1)
                    git("-c", "user.name=%s" % AUTHOR[0], "-c", "user.email=%s" % AUTHOR[1], "commit", "-q", "-m",
                        "Publish edited outlook (%s)\n\nPublished from the edit room on model run %s. Squares changed "
                        "from the model by day: %s." % (local, run, ", ".join(str(c) for c in changed)))
                    git("push", "-q", "origin", "HEAD:main", timeout=180)
                except subprocess.CalledProcessError as e:
                    last = (e.stderr or e.stdout or str(e)).strip()
                    log("live publish attempt %d failed: %s" % (attempt + 1, last))
                    continue
                except subprocess.TimeoutExpired:
                    last = "GitHub didn't respond in time"
                    log("live publish attempt %d timed out" % (attempt + 1))
                    continue
                sha = git("rev-parse", "--short", "HEAD").stdout.strip()
                log("LIVE publish %s: base %s%s, changed per day %s" % (sha, run, " (tab opened on %s)" % body.get("base_run") if res[1] else "", changed))
                return self._send(200, {"ok": True, "mode": "live", "published_at": now, "report": rep,
                                        "warnings": warnings, "commit": sha, "url": LIVE_URL,
                                        "run_date": run, "newer_run": bool(res[1])})
            return self._send(502, {"ok": False, "problems": ["Couldn't push to GitHub after 3 tries: " + last[-300:]]})


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    if os.path.realpath(CODE) == os.path.realpath(MANAGED_CLONE):
        msg = ("refusing to run from the synced clone %s: its code changes with every GitHub commit. "
               "Install the fixed copy with editroom/install.sh (see editroom/README.md)." % MANAGED_CLONE)
        log(msg)
        sys.exit(msg)
    os.makedirs(SANDBOX, exist_ok=True)
    log("edit room starting on 127.0.0.1:%d, code from %s, data from %s" % (PORT, CODE, REPO))
    Server(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
