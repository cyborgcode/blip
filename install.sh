#!/usr/bin/env bash
# Installs LinkDesk for the current user. Run it on BOTH machines.
set -euo pipefail

cd "$(dirname "$0")"
SRC="$(pwd)"
APP="$HOME/.local/share/linkdesk"
EXT_UUID="linkdesk@linkdesk.local"
EXT_DIR="$HOME/.local/share/gnome-shell/extensions/$EXT_UUID"

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

if ! python3 -c 'import ssl, sys; sys.exit(0 if hasattr(ssl.SSLContext, "set_psk_client_callback") else 1)'; then
  echo "LinkDesk needs Python 3.13 or newer (Ubuntu 25.04 or later). This machine has $(python3 --version)."
  exit 1
fi
case "${XDG_CURRENT_DESKTOP:-}" in
  *GNOME*) ;;
  *) echo "Warning: LinkDesk is built for GNOME; this session reports '${XDG_CURRENT_DESKTOP:-unknown}'." ;;
esac

say "Installing packages (sudo will ask for your password)"
sudo apt-get install -y python3-evdev python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 pulseaudio-utils

say "Allowing your user to read keyboards/mice and to create virtual ones"
echo 'KERNEL=="uinput", SUBSYSTEM=="misc", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"' \
  | sudo tee /etc/udev/rules.d/60-linkdesk-uinput.rules >/dev/null
echo uinput | sudo tee /etc/modules-load.d/linkdesk-uinput.conf >/dev/null
sudo modprobe uinput
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=misc --sysname-match=uinput || true
sudo usermod -aG input "$USER"

if command -v ufw >/dev/null 2>&1 && sudo ufw status 2>/dev/null | grep -q "Status: active"; then
  say "Opening LinkDesk's ports in the firewall"
  sudo ufw allow 24850/tcp comment 'LinkDesk'
  sudo ufw allow 24851/udp comment 'LinkDesk discovery'
fi

say "Installing LinkDesk into $APP"
rm -rf "$APP"
mkdir -p "$APP" "$HOME/.local/bin"
cp -r "$SRC/linkdesk" "$APP/"
find "$APP" -name '__pycache__' -prune -exec rm -rf {} +
install -m 755 "$SRC/bin/linkdesk" "$HOME/.local/bin/linkdesk"

say "Installing the GNOME Shell extension"
rm -rf "$EXT_DIR"
mkdir -p "$(dirname "$EXT_DIR")"
cp -r "$SRC/extension/$EXT_UUID" "$EXT_DIR"
python3 - "$EXT_UUID" <<'EOF'
import ast, subprocess, sys
uuid = sys.argv[1]
cur = subprocess.run(['gsettings', 'get', 'org.gnome.shell', 'enabled-extensions'],
                     capture_output=True, text=True).stdout.strip()
items = [] if not cur or cur.startswith('@as') else ast.literal_eval(cur)
if uuid not in items:
    items.append(uuid)
    subprocess.run(['gsettings', 'set', 'org.gnome.shell', 'enabled-extensions', str(items)], check=True)
EOF
gsettings set org.gnome.shell disable-user-extensions false

say "Installing the background service"
mkdir -p "$HOME/.config/systemd/user"
cp "$SRC/systemd/linkdesk.service" "$HOME/.config/systemd/user/linkdesk.service"
systemctl --user daemon-reload
systemctl --user enable linkdesk.service >/dev/null

cat <<EOF

Installed. Next steps:

  1. Pair the machines (once). On the desktop:
       ~/.local/bin/linkdesk init --name Desktop --color blue
     It prints a pairing code. On the laptop:
       ~/.local/bin/linkdesk pair <CODE> --name Laptop --color orange

  2. Log out and back in on BOTH machines. GNOME loads the extension and your
     new "input" group membership only at login. LinkDesk then starts by itself.

  3. Check everything:  linkdesk doctor
EOF
