# Outlook edit room

Josh's morning editor for the daily category outlook (manual outlook, Oct 2026).

**Open it:** http://localhost:8417/ on the Mac (bookmark it). A LaunchAgent keeps the server running:
`~/Library/LaunchAgents/au.com.cyclonesoz.edit-room.plist`, logs in `~/.cyclonesoz/edit-room/`.

**Each morning:** the editor starts from your last published edit carried forward (yesterday's
days 2-8 are today's days 1-7; the new day 8 comes from the model). Squares outlined magenta are
where the new model run changed its mind and now disagrees sharply with you. Paint, box or outline
squares with a category or Upgrade/Downgrade; days 5-8 use the public map's coarse scale. Open
Preview to see the public page itself drawing your draft: anything you changed that its smoothing
would remove is outlined red. Then Publish.

**Squares (from 1 Nov 2026):** the squares are 0.36 degrees, about four times as many as the model's own
0.72 degree points (about 5,200 in all). The model run is unchanged. `pipeline/manual_compose.py`
(`densify`) keeps every model point exactly as it is and adds a point halfway between neighbours, flagged
`interp`, taking its tiers from the public map's own test so unedited shapes stay put (shapes overlap
92-94%; the odd borderline patch of a square or two can drop off, and Preview outlines any you changed in
red). Publish writes all of them, so `outlook.json` is about four times the size. The **overnight run stays
on the model's own points** (Josh, 1 Nov 2026): it reads your edit at those points and publishes the old grid,
exactly as before, so between the 4 am run and your morning Publish the public maps are on the model's
squares. Your painted finer squares are kept in `edits.json` and carry forward into the editor each morning.
The **7x7** brush covers what 3x3 did before. An edit made on the old squares carries onto the new ones by
the same test.
`pipeline/verify.py` skips the added points. To go back, revert the commit: edits and files on the finer
squares still read fine, and the next publish is back to the model's own points.

**Town names and the model overlay (from 1 Nov 2026):** the map draws its own town names (`towns.json`, the
website's list with duplicates removed: dark type on a white edge, a dot on each town, bigger for bigger
places, more as you zoom, a name moves to the left of its dot rather than overlap another). Esri's own place
layer is no longer used; its base map still is. The **Town names** tick hides them. The **Model** buttons
(SCP, SHIP, SWEAT) paint the model viewer's field under the names and over the squares, with its legend and
its colour tables (tone and all) and the value under the pointer in the hover card. The time list is **Day max**
(the highest value in the outlook day, 00Z to 00Z) or one of the run's 3-hourly steps, in this Mac's time zone;
the slider is how strongly it shows. It follows the day tabs, uses the newest complete 0.25 degree ECMWF run
that has the field, and reads it through this server (`/models/...`, which only passes the run list, manifests
and ECMWF frames), because the bucket answers only the website's own origins. If a viewer palette changes,
update `MV_PAL` in `editor.html` (source: `src/components/modelViewer/palettes.js` in the website repo).

**Publishing is live (from 8 Oct 2026):** Publish checks the outlook (every point and day present,
day 1 is today, every member summary agrees with your map), commits it to main with the Mac's
GitHub login and pushes; the editor then watches the website until it serves your outlook. The app
caches it for up to 30 minutes more. To drop back to sandbox mode (Publish only writes to
`~/.cyclonesoz/edit-room/sandbox/`, viewable at http://localhost:8417/sandbox/), create the file
`~/.cyclonesoz/edit-room/SANDBOX_MODE`; delete it to go live again.

**How it fits together:** `server.py` (standard-library Python) works on its own clone of this repo
in `~/.cyclonesoz/edit-room/repo`, refreshed from GitHub when the editor loads, and uses
`pipeline/manual_compose.py`, the same code the nightly pipeline uses to carry edits forward, so
the preview, the publish and the overnight carry-forward always agree.

**Its code is installed by hand (from 3 Dec 2026, launch security audit).** The clone follows main,
and main takes commits from GitHub jobs that hold a write token, so code from the clone must never
run on the Mac by itself. `server.py`, `editor.html`, `install.sh` and `pipeline/manual_compose.py`
run from a fixed copy in `~/.cyclonesoz/edit-room/code` (the LaunchAgent points there; the server
refuses to start from the clone). The clone is data only. When main has newer edit room code, the
editor says so and keeps running the installed copy. To update, look at what changed on GitHub, then
run the installed copy of the installer. It shows the commit and every changed line, and installs
only if you type `yes`:

    ~/.cyclonesoz/edit-room/code/editroom/install.sh

The copy it replaces is kept in `~/.cyclonesoz/edit-room/code.old`. So a change to `editroom/` or
`manual_compose.py` merged to main is not live in the edit room until someone runs the installer
(the nightly pipeline on GitHub uses main's `manual_compose.py` straight away, as before).

**From the admin app on the phone (5 Dec 2026).** Josh: "We need the Severe Storm Outlook editor on
the app as well. I need to be able to edit that and send that off." The CyclonesOZ admin app has its
own touch editor at cyclonesoz.com.au/hq/outlook, and it works with the Mac off:

- It opens on `docs/archive/manual/editor-state.json` (the same starting map, model categories and
  review squares as this editor, about 30 KB over the wire), written by
  `.github/workflows/phone-editor.yml` running `pipeline/phone_editor.py state` after every nightly
  build, after every Publish from here, and when the app asks.
- Its Publish goes to the website's Base44 function `outlookEditor` (Josh's accounts only), which
  starts that workflow with `action: publish`. The job runs `pipeline/phone_editor.py publish`,
  which imports this server's own `build`, `run_checks`, `review_flags` and `editor_points` and
  writes the same 11 files this Publish does, so the two can never disagree. A problem shows in the
  app; nothing is written.
- Both write `edits.json`, so each starts from the other's last publish. A phone publish is marked
  `"published_from": "admin app"` in it.
- The function holds a fine-grained GitHub token (Base44 secret `OUTLOOK_GITHUB_TOKEN`) for this repo
  only, with Actions read and write and **no Contents permission**: it can start and read workflows
  but can't change code or files. Never widen it to Contents: that would let Base44 change the code
  the write-token jobs run, the hole the 3 Dec audit closed.
- Nothing new runs on the Mac, and this server is unchanged.

To turn the phone path off: delete the `OUTLOOK_GITHUB_TOKEN` secret in Base44 (the page then says it
isn't set up), or disable the "Admin app outlook editor" workflow in the Actions tab.

**Restart / stop:**
`launchctl kickstart -k gui/$(id -u)/au.com.cyclonesoz.edit-room` /
`launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/au.com.cyclonesoz.edit-room.plist`
