#!/usr/bin/env bash
# Removes Blip for the current user. Add --purge to also forget the pairing and settings.
set -uo pipefail

APP_ID="io.github.cyborgcode.Blip"
UUID="blip-helper@cyborgcode.github.io"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

systemctl --user disable --now blip.service >/dev/null 2>&1
gdbus call --session --dest "$APP_ID" --object-path /io/github/cyborgcode/Blip \
  --method org.gtk.Actions.Activate quit '[]' '{}' >/dev/null 2>&1
rm -f "$UNIT_DIR/blip.service"
systemctl --user daemon-reload >/dev/null 2>&1

python3 - "$UUID" <<'EOF'
import ast, subprocess, sys
uuid = sys.argv[1]
cur = subprocess.run(['gsettings', 'get', 'org.gnome.shell', 'enabled-extensions'],
                     capture_output=True, text=True).stdout.strip()
items = [] if not cur or cur.startswith('@as') else ast.literal_eval(cur)
if uuid in items:
    items.remove(uuid)
    subprocess.run(['gsettings', 'set', 'org.gnome.shell', 'enabled-extensions', str(items)])
EOF

rm -rf "$DATA/gnome-shell/extensions/$UUID" "$DATA/blip" "$HOME/.local/bin/blip"
rm -f "$DATA/applications/$APP_ID.desktop" "$DATA/icons/hicolor/scalable/apps/$APP_ID.svg"
update-desktop-database -q "$DATA/applications" >/dev/null 2>&1
gtk-update-icon-cache -q -t -f "$DATA/icons/hicolor" >/dev/null 2>&1

if [ "${1:-}" = "--purge" ]; then
  rm -rf "${BLIP_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/blip}"
  echo "Blip removed, along with its pairing and settings."
else
  echo "Blip removed. Your pairing and settings are kept in ~/.config/blip (use --purge to delete them)."
fi
echo "GNOME keeps Blip's helper loaded until you log out."
