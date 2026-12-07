# Blip

Use two GNOME computers side by side, like one desk with two screens, where **each
computer keeps its own cursor**.

- Push your cursor through the edge that faces the other computer and it "blips" over:
  it vanishes from your screen and appears on the other one as a colored arrow with
  your name on it.
- The other computer's own cursor stays where it is, normal as ever. Both cursors can
  be on the same screen at once, and both can point, click, right-click, scroll and drag.
- Your keyboard follows your cursor. If both cursors are on the same screen, both
  keyboards type into the window that has focus; whoever clicked last chose that window.
- Copy on one computer, paste on the other (text and images).
- Headphones plugged into one computer can play the sound of either one; switch with
  the top-bar menu or **Super+Alt+H**.

Made for Ubuntu 25.04 or newer (GNOME 46–50 on Wayland), with both computers on the
same network.

## Install (on both computers)

```bash
git clone https://github.com/cyborgcode/blip.git
cd blip
./install.sh
```

No sudo needed. If a package is missing, the installer prints the one `apt` command to
run first. Blip then appears in the app grid and runs in the background from now on.

**Log out and back in once** on each computer. Blip comes with a small helper for GNOME
Shell (only the compositor can draw a second cursor and click on its behalf on
Wayland), and GNOME loads it at login. Until then Blip shows a reminder at the top of
its window.

## Pair (once)

1. Open Blip on one computer and choose **Create a pairing code**.
2. Open Blip on the other computer and type that code in.

They find each other on the network and connect. The code is the key: only a computer
that has it can connect, and everything between the two (keystrokes included) is
encrypted with it.

From a terminal instead: `blip init` on the first computer, `blip pair CODE` on the
second.

## Arrange the screens

In Blip, choose **Arrange screens** and drag the other computer's screen to where it
sits on your desk, like GNOME's Displays settings. The cursors cross only where the two
screens touch. The other computer picks up the same arrangement, mirrored.

## Using it

| | |
|---|---|
| Go to the other screen | Push through the edge shown in Arrange screens |
| Come back | Push back through the same edge, or press **Ctrl+Alt+Shift+Esc** |
| The visitor's name tag | Shows when it arrives and when it stops |
| An idle visitor | Fades out after about 3 seconds; reappears where it was when it moves |
| Dragging | Works with either cursor. While you drag with your own mouse, the visitor still moves, but its clicks and keys wait until you let go |
| Sound | Top-bar icon → *Hear …*, or **Super+Alt+H**; set where the headphones are in Blip |
| Clipboard | Shared automatically; turn it off in Blip |

Blip follows each computer's accessibility settings: the name tags and the window use
your text size (Large Text included), the visiting cursor is drawn at your cursor size
on any display scale, and with Zoom on, the zoomed view stays put while your cursor is
on the other computer.

On the screen being visited, whichever mouse moved last drives the real pointer. When
the visitor moves, your own cursor waits as a plain arrow; move your mouse and it
carries on from there (so move before you click).

## Commands

```
blip                 open the window
blip status          what's connected, where each cursor is
blip doctor          check the setup and say what to fix
blip init / pair     pair from the terminal
blip headphones here|there|off
blip listen here|there|toggle
```

## If the computers don't find each other

- Run `blip doctor` on both.
- If the **ufw** firewall is on: `sudo ufw allow 24850/tcp && sudo ufw allow 24851/udp`
- Some routers block discovery between devices. On either computer, choose **Quit
  Blip** from its window menu, set `"peer_host"` to the other computer's address in
  `~/.config/blip/config.json`, then open Blip again.

Wi-Fi power saving can make the visiting cursor stutter. A cable on either computer
helps most; on a plugged-in laptop you can also turn power saving off:

```bash
sudo iw dev "$(iw dev | awk '/Interface/{print $2; exit}')" power_save off
```

## Uninstall

```bash
./uninstall.sh            # keeps your pairing in ~/.config/blip
./uninstall.sh --purge    # forgets it too
```

### Coming from LinkDesk

`install.sh` removes LinkDesk's app, service and extension for you. LinkDesk also made
three system changes that Blip doesn't need; to undo them:

```bash
sudo rm -f /etc/udev/rules.d/60-linkdesk-uinput.rules /etc/modules-load.d/linkdesk-uinput.conf && sudo udevadm control --reload-rules && sudo gpasswd -d "$USER" input
```

## How it works

```
 desktop                                     laptop
 ┌──────────────────────────────┐            ┌──────────────────────────────┐
 │ GNOME Shell + Blip helper    │            │ GNOME Shell + Blip helper    │
 │  · watches your edge         │            │  · draws the visitor cursor  │
 │  · captures mouse + keyboard │            │  · clicks/types for it       │
 │    while your cursor is away │            │  · clipboard in/out          │
 └──────────────┬───────────────┘            └──────────────▲───────────────┘
                │ D-Bus                                     │ D-Bus
 ┌──────────────▼───────────────┐  TLS (key from the code)  ┌┴─────────────────────────────┐
 │ Blip app (runs in background)│ ────────────────────────▶ │ Blip app                     │
 └──────────────────────────────┘   input, clipboard, sound └──────────────────────────────┘
```

- **App** (`blip/`, Python + GTK 4/libadwaita): the window, pairing, discovery (UDP
  24851), the encrypted link (TCP 24850), settings, sound (PulseAudio/PipeWire tools).
  It runs as a systemd user service, `blip.service`.
- **Helper** (`helper/`, a GNOME Shell extension the app installs and enables itself):
  the parts only the compositor can do on Wayland. While your cursor is away it holds a
  modal grab so your input goes to the other computer instead of your windows, and it
  hides your cursor. For a visitor, it draws the colored arrow and uses a virtual mouse
  and keyboard to click and type where that arrow is. If the app stops, the helper
  immediately gives you your cursor back.
- Copies marked as secret by password managers are never sent.

## Development

```bash
python3 -m unittest discover -s tests                  # protocol, layout, two apps over loopback
python3 tests/headless/run_two_shells.py /tmp/shots    # two private headless GNOME Shells
```

The second test starts two headless GNOME Shells with the real helper and app in each,
pairs them, and checks crossing, clicks, typing, the drag rule, both cursors swapped,
clipboard, going home and what happens if the app dies, saving screenshots along the
way. It doesn't touch the desktop you're logged into.

## Not yet

- Touchpad gestures (three- and four-finger swipes, pinch) stay on their own computer.
- While the *visitor* is dragging, wait for it to finish before you click: GNOME
  doesn't let Blip hold your click back, so it would land where the drag is.
- When both cursors are on the *other* screens at the same time, the visiting cursor
  can click and type but doesn't show hover effects.
- Dragging files between the computers.
