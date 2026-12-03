#!/bin/sh
# Installs the severe-watch map on this Mac: copies it to ~/.cyclonesoz/severe-map and runs it at
# login on http://localhost:8419/ (launchd, like the edit room). Run it again after changing the map.
#
# Since 23 Nov 2026 it also refreshes itself: a second launch agent runs severemap/refresh.py at
# 4:25, 5:15 and 6:45 am (and at login), which runs the morning scan on this Mac in print-only
# mode and keeps the newest areas for the map. For that it keeps its own Python
# (~/.cyclonesoz/severe-map/venv) and its own clone of this repo (~/.cyclonesoz/severe-map/repo).
#
# The scan's CODE is a fixed copy, ~/.cyclonesoz/severe-map/scan/pipeline (4 Dec 2026, launch
# security audit). The clone is data only: scan/docs, scan/alerts and scan/data link into it. The
# copy changes only here, after this script shows every changed line and you type "yes". To take
# newer scan code from GitHub main, run the INSTALLED copy of this script (one you already trust):
#
#   sh severemap/install.sh                      install or update from this checkout (map + scan code)
#   sh ~/.cyclonesoz/severe-map/install.sh scan  update only the scan code, from GitHub main
#   sh severemap/install.sh remove               stop both and remove the login items (the files stay)
set -e
SRC=$(cd "$(dirname "$0")" && pwd)
DEST="$HOME/.cyclonesoz/severe-map"
LABEL=au.com.cyclonesoz.severe-map
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
RLABEL=au.com.cyclonesoz.severe-map-refresh
RPLIST="$HOME/Library/LaunchAgents/$RLABEL.plist"

# install_scan CHECKOUT: copy CHECKOUT/pipeline to $DEST/scan/pipeline after showing the diff and a "yes"
install_scan() {
  from="$1/pipeline"
  [ -f "$from/alert_scan.py" ] || { echo "No pipeline/alert_scan.py in $1"; exit 1; }
  mkdir -p "$DEST/scan"
  if [ -d "$DEST/scan/pipeline" ] && diff -rq -x __pycache__ "$DEST/scan/pipeline" "$from" >/dev/null 2>&1; then
    echo "Scan code already matches $1."
  else
    echo "Scan code from $1"
    git -C "$1" log -1 --format='  commit %H%n  %an <%ae>, %ad%n  %s' 2>/dev/null || true
    if [ -d "$DEST/scan/pipeline" ]; then
      diff -ru -x __pycache__ "$DEST/scan/pipeline" "$from" || true
    else
      echo "new: $(ls "$from" | wc -l | tr -d ' ') files in pipeline/"
    fi
    printf 'Install this scan code into %s? Type yes: ' "$DEST/scan/pipeline"
    read -r answer || answer=""
    [ "$answer" = yes ] || { echo "Scan code not installed; nothing changed."; exit 1; }
    new=$(mktemp -d "$DEST/scan/pipeline.new.XXXXXX")
    cp -R "$from/." "$new/"
    rm -rf "$new/__pycache__"
    chmod 755 "$new"
    note="Scan code installed."
    if [ -d "$DEST/scan/pipeline" ]; then
      rm -rf "$DEST/scan/pipeline.old"
      mv "$DEST/scan/pipeline" "$DEST/scan/pipeline.old"
      note="Scan code installed (the copy it replaced is in $DEST/scan/pipeline.old)."
    fi
    mv "$new" "$DEST/scan/pipeline"
    { git -C "$1" rev-parse HEAD 2>/dev/null || echo "(not a git checkout)"; echo "from $1"; date; } > "$DEST/scan/INSTALLED"
    echo "$note"
  fi
  for d in docs alerts data; do ln -sfn "../repo/$d" "$DEST/scan/$d"; done
}

if [ "$1" = remove ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  launchctl bootout "gui/$(id -u)/$RLABEL" 2>/dev/null || true
  rm -f "$PLIST" "$RPLIST"
  echo "Severe map stopped; $DEST left in place."
  exit 0
fi

if [ "$1" = scan ]; then
  [ -d "$DEST/repo/.git" ] || { echo "No clone at $DEST/repo: run the full install from a checkout first."; exit 1; }
  echo "Refreshing $DEST/repo from GitHub main..."
  git -C "$DEST/repo" fetch -q --depth=1 origin main
  git -C "$DEST/repo" reset -q --hard FETCH_HEAD
  install_scan "$DEST/repo"
  exit 0
fi

[ "$SRC" != "$DEST" ] || { echo "Run the full install from a checkout (sh severemap/install.sh), or use: $0 scan"; exit 1; }
CHECKOUT=$(cd "$SRC/.." && pwd)
mkdir -p "$DEST/data"
cp "$SRC/server.py" "$SRC/index.html" "$SRC/basemap-style.json" "$SRC/refresh.py" "$SRC/install.sh" "$DEST/"

# The scan's own Python. Same packages the alert-scan workflow pins, at the newest versions that
# still run on macOS's Python 3.9.
if [ ! -x "$DEST/venv/bin/python" ]; then
  /usr/bin/python3 -m venv "$DEST/venv"
  "$DEST/venv/bin/python" -m pip install --quiet --upgrade pip
fi
"$DEST/venv/bin/python" -m pip install --quiet "numpy==2.0.2" "scipy==1.13.1" "pillow==11.3.0" "contourpy==1.3.0"
[ -d "$DEST/repo/.git" ] || git clone -q --depth=1 https://github.com/CyclonesOZ/cyclonesoz-outlook.git "$DEST/repo"
install_scan "$CHECKOUT"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootout "gui/$(id -u)/$RLABEL" 2>/dev/null || true

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>$DEST/server.py</string>
  </array>
  <key>WorkingDirectory</key><string>$DEST</string>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$DEST/launchd.log</string>
  <key>StandardErrorPath</key><string>$DEST/launchd.log</string>
</dict>
</plist>
EOF

# 4:25 am catches the 4 am run; 5:15 and 6:45 catch a late one. The Mac's clock is Perth time.
cat > "$RPLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$RLABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/caffeinate</string><string>-i</string>
    <string>/usr/bin/python3</string>
    <string>$DEST/refresh.py</string>
  </array>
  <key>WorkingDirectory</key><string>$DEST</string>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Hour</key><integer>4</integer><key>Minute</key><integer>25</integer></dict>
    <dict><key>Hour</key><integer>5</integer><key>Minute</key><integer>15</integer></dict>
    <dict><key>Hour</key><integer>6</integer><key>Minute</key><integer>45</integer></dict>
  </array>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$DEST/refresh-launchd.log</string>
  <key>StandardErrorPath</key><string>$DEST/refresh-launchd.log</string>
</dict>
</plist>
EOF
launchctl bootstrap "gui/$(id -u)" "$PLIST"
launchctl bootstrap "gui/$(id -u)" "$RPLIST"
echo "Severe map: http://localhost:8419/ (refreshes itself at 4:25, 5:15 and 6:45 am)"
