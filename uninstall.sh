#!/usr/bin/env bash
# Removes LinkDesk for the current user. Add --purge to also delete the pairing/config.
set -uo pipefail

EXT_UUID="linkdesk@linkdesk.local"

systemctl --user disable --now linkdesk.service 2>/dev/null
rm -f "$HOME/.config/systemd/user/linkdesk.service"
systemctl --user daemon-reload

python3 - "$EXT_UUID" <<'EOF'
import ast, subprocess, sys
uuid = sys.argv[1]
cur = subprocess.run(['gsettings', 'get', 'org.gnome.shell', 'enabled-extensions'],
                     capture_output=True, text=True).stdout.strip()
items = [] if not cur or cur.startswith('@as') else ast.literal_eval(cur)
if uuid in items:
    items.remove(uuid)
    subprocess.run(['gsettings', 'set', 'org.gnome.shell', 'enabled-extensions', str(items)])
EOF
rm -rf "$HOME/.local/share/gnome-shell/extensions/$EXT_UUID" "$HOME/.local/share/linkdesk" "$HOME/.local/bin/linkdesk"

if [ "${1:-}" = "--purge" ]; then
  rm -rf "${XDG_CONFIG_HOME:-$HOME/.config}/linkdesk"
fi

echo "Removing system changes (sudo will ask for your password)"
sudo rm -f /etc/udev/rules.d/60-linkdesk-uinput.rules /etc/modules-load.d/linkdesk-uinput.conf
sudo udevadm control --reload-rules
sudo gpasswd -d "$USER" input >/dev/null 2>&1 || true

echo "LinkDesk removed. Log out and back in to finish."
