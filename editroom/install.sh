#!/bin/bash
# Installs or updates the edit room's code on this Mac, by hand.
#
# The edit room never runs code straight from GitHub (see the top of server.py). Its code lives in
# ~/.cyclonesoz/edit-room/code and changes only when someone runs this script, reads what changed,
# and types "yes". To update, run the INSTALLED copy, so the script doing the install is one you
# already trust:
#
#   ~/.cyclonesoz/edit-room/code/editroom/install.sh          update from GitHub main
#   editroom/install.sh /path/to/a/checkout                   first install, or from a checkout
#
# With no argument it refreshes the edit room's own clone (~/.cyclonesoz/edit-room/repo) from GitHub
# main and installs from that. Either way it shows the commit and every changed line before asking.
# The copy it replaces is kept in ~/.cyclonesoz/edit-room/code.old (to go back: move it over code,
# then launchctl kickstart -k gui/$(id -u)/au.com.cyclonesoz.edit-room).
set -euo pipefail

BASE="$HOME/.cyclonesoz/edit-room"
CLONE="$BASE/repo"
DEST="$BASE/code"
LABEL="au.com.cyclonesoz.edit-room"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
FILES="editroom/server.py editroom/editor.html editroom/install.sh pipeline/manual_compose.py"

if [ $# -ge 1 ]; then
  SRC="$(cd "$1" && pwd)"
else
  SRC="$CLONE"
  echo "Refreshing $CLONE from GitHub main..."
  git -C "$CLONE" fetch -q --depth=1 origin main
  git -C "$CLONE" reset -q --hard FETCH_HEAD
fi
[ "$(cd "$SRC" && pwd -P)" != "$(mkdir -p "$DEST" && cd "$DEST" && pwd -P)" ] || { echo "The source can't be the installed copy itself."; exit 1; }

echo
echo "Source: $SRC"
git -C "$SRC" log -1 --format='Commit: %H%nAuthor: %an <%ae>, %ad%n    %s'
dirty="$(git -C "$SRC" status --porcelain -- $FILES)"
if [ -n "$dirty" ]; then echo "NOTE: these files have uncommitted changes in the source:"; echo "$dirty"; fi
echo

changed=""
for f in $FILES; do
  [ -f "$SRC/$f" ] || { echo "Missing in the source: $f"; exit 1; }
  if [ ! -f "$DEST/$f" ]; then
    echo "new: $f ($(wc -l < "$SRC/$f" | tr -d ' ') lines)"
    changed="$changed $f"
  elif ! cmp -s "$DEST/$f" "$SRC/$f"; then
    diff -u "$DEST/$f" "$SRC/$f" || true
    changed="$changed $f"
  fi
done
if [ -z "$changed" ]; then
  echo "The installed code already matches this source. Nothing to do."
  exit 0
fi

echo
echo "Changed:$changed"
printf 'Install this into %s and restart the edit room? Type yes: ' "$DEST"
read -r answer
[ "$answer" = "yes" ] || { echo "Nothing installed."; exit 1; }

new="$(mktemp -d "$BASE/code.new.XXXXXX")"
for f in $FILES; do
  mkdir -p "$new/$(dirname "$f")"
  cp "$SRC/$f" "$new/$f"
done
chmod 755 "$new/editroom/install.sh"
printf 'commit %s\nfrom %s\ninstalled %s\n' "$(git -C "$SRC" rev-parse HEAD)" "$SRC" "$(date '+%Y-%m-%d %H:%M %Z')" > "$new/INSTALLED"
if [ -n "$(ls -A "$DEST" 2>/dev/null)" ]; then
  rm -rf "$BASE/code.old"
  mv "$DEST" "$BASE/code.old"
else
  rmdir "$DEST" 2>/dev/null || true
fi
mv "$new" "$DEST"

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>$DEST/editroom/server.py</string>
  </array>
  <key>WorkingDirectory</key><string>$BASE</string>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$BASE/launchd.log</string>
  <key>StandardErrorPath</key><string>$BASE/launchd.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
for _ in 1 2 3 4 5; do
  launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null && break
  sleep 1
done
for _ in $(seq 1 15); do
  if [ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8417/ || true)" = "200" ]; then
    echo "Installed and running: http://localhost:8417/"
    exit 0
  fi
  sleep 1
done
echo "Installed, but the edit room didn't answer on http://localhost:8417/ yet. Check $BASE/launchd.log and $BASE/server.log."
exit 1
