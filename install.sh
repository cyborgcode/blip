#!/usr/bin/env bash
# Installs Blip for the current user. Run it on BOTH computers. No sudo needed.
set -euo pipefail

cd "$(dirname "$0")"
SRC="$(pwd)"
APP_ID="io.github.cyborgcode.Blip"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
APP="$DATA/blip"
BIN="$HOME/.local/bin"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

# --- What this computer needs -------------------------------------------------
if ! python3 -c 'import ssl, sys; sys.exit(0 if hasattr(ssl.SSLContext, "set_psk_client_callback") else 1)'; then
  echo "Blip needs Python 3.13 or newer (Ubuntu 25.04 or later). This computer has $(python3 --version 2>&1)."
  exit 1
fi
case "${XDG_CURRENT_DESKTOP:-}" in
  *GNOME*) ;;
  *) echo "Note: Blip is made for GNOME; this session says '${XDG_CURRENT_DESKTOP:-unknown}'." ;;
esac

missing=()
python3 - <<'EOF' || missing+=(python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1)
import sys
try:
    import gi, cairo  # noqa: F401
    gi.require_version('Gtk', '4.0')
    gi.require_version('Adw', '1')
    from gi.repository import Adw, Gtk  # noqa: F401
    gi.require_foreign('cairo')
except Exception as e:
    print('Missing GTK 4 / libadwaita for Python: %s' % e)
    sys.exit(1)
if (Adw.get_major_version(), Adw.get_minor_version()) < (1, 6):
    print('Blip needs libadwaita 1.6 or newer (this computer has %d.%d).'
          % (Adw.get_major_version(), Adw.get_minor_version()))
    sys.exit(1)
EOF
for tool in pactl parec pacat; do
  command -v "$tool" >/dev/null 2>&1 || { missing+=(pulseaudio-utils); break; }
done
command -v glib-compile-schemas >/dev/null 2>&1 || missing+=(libglib2.0-bin)
if [ ${#missing[@]} -gt 0 ]; then
  echo
  echo "Blip needs a few packages first. Install them with:"
  echo
  echo "  sudo apt install $(printf '%s\n' "${missing[@]}" | sort -u | tr '\n' ' ')"
  echo
  echo "then run ./install.sh again."
  exit 1
fi

# --- Clear out the old LinkDesk, if it is here ----------------------------------
old_ext="linkdesk@linkdesk.local"
if [ -e "$UNIT_DIR/linkdesk.service" ] || [ -d "$DATA/linkdesk" ] || [ -d "$DATA/gnome-shell/extensions/$old_ext" ]; then
  say "Removing the old LinkDesk"
  systemctl --user disable --now linkdesk.service >/dev/null 2>&1 || true
  rm -f "$UNIT_DIR/linkdesk.service"
  rm -rf "$DATA/linkdesk" "$DATA/gnome-shell/extensions/$old_ext" "$BIN/linkdesk"
  gnome-extensions disable "$old_ext" >/dev/null 2>&1 || true
fi

# --- Stop a running Blip so the new files take over ---------------------------
systemctl --user stop blip.service >/dev/null 2>&1 || true
gdbus call --session --dest "$APP_ID" --object-path /io/github/cyborgcode/Blip \
  --method org.gtk.Actions.Activate quit '[]' '{}' >/dev/null 2>&1 || true

# --- Copy the app -------------------------------------------------------------
say "Installing Blip into $APP"
rm -rf "$APP"
mkdir -p "$APP" "$BIN"
cp -r "$SRC/blip" "$SRC/helper" "$SRC/data" "$APP/"
find "$APP" \( -name '__pycache__' -o -name 'gschemas.compiled' \) -prune -exec rm -rf {} +
install -m 755 "$SRC/bin/blip" "$BIN/blip"

mkdir -p "$DATA/applications" "$DATA/icons/hicolor/scalable/apps"
sed "s|^Exec=blip|Exec=$BIN/blip|" "$SRC/data/$APP_ID.desktop" > "$DATA/applications/$APP_ID.desktop"
cp "$SRC/data/icons/$APP_ID.svg" "$DATA/icons/hicolor/scalable/apps/"
update-desktop-database -q "$DATA/applications" >/dev/null 2>&1 || true
gtk-update-icon-cache -q -t -f "$DATA/icons/hicolor" >/dev/null 2>&1 || true

say "Installing Blip's GNOME Shell helper"
PYTHONPATH="$APP" python3 -c 'from blip import helper; helper.ensure_installed(force=True)'

say "Starting Blip in the background (and at every login)"
mkdir -p "$UNIT_DIR"
cp "$SRC/data/blip.service" "$UNIT_DIR/blip.service"
systemctl --user daemon-reload
systemctl --user enable blip.service >/dev/null 2>&1
systemctl --user restart blip.service || echo "  (could not start it now; it will start at the next login)"

# Open the window so you can pair, once the background copy is up.
if [ -n "${WAYLAND_DISPLAY:-}${DISPLAY:-}" ]; then
  for _ in $(seq 20); do
    if gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus \
         --method org.freedesktop.DBus.NameHasOwner "$APP_ID" 2>/dev/null | grep -q true; then
      break
    fi
    sleep 0.25
  done
  ( "$BIN/blip" >/dev/null 2>&1 & )
fi

firewall=""
if systemctl is-active --quiet ufw 2>/dev/null; then
  firewall="
  The ufw firewall is on. If the computers can't find each other, run:
       sudo ufw allow 24850/tcp && sudo ufw allow 24851/udp
"
fi

cat <<EOF

Blip is installed. It is in your app grid, and it runs in the background.

  1. Pair the two computers (once): in Blip on one computer, choose
     "Create a pairing code"; type that code into Blip on the other one.

  2. Log out and back in once on each computer. GNOME only loads Blip's
     helper at login; until then Blip shows a reminder at the top.

  3. If something seems off:  blip doctor
$firewall
EOF
case ":$PATH:" in
  *":$BIN:"*) ;;
  *) echo "  (blip is in $BIN, which is not on your PATH yet; it will be after you log in again.)" ;;
esac
