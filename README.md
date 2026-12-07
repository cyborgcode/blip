# LinkDesk

Use two Ubuntu GNOME computers like one computer with two screens.

- Push the cursor off the edge of one screen and it appears on the other machine.
- Every keyboard, mouse and touchpad works on both screens. Touchpad tap-to-click,
  two-finger scrolling and gestures keep working, because the other machine receives
  a virtual copy of the real device.
- The cursor is drawn as a colored arrow with a name tag, so you can always see which
  machine's mouse or touchpad is moving it.
- The headphones follow the cursor: you hear whichever machine the cursor is on.
- Everything between the machines is encrypted with a pairing code.

Requirements: Ubuntu 25.04 or newer (Python 3.13+) with GNOME 46–50 on both machines,
on the same local network.

## Install (on both machines)

Copy this folder to both machines, then on each one:

```bash
./install.sh
```

It installs a few packages, lets your user read input devices and create virtual ones
(the `input` group and `/dev/uinput`), and installs the GNOME Shell extension and a
background service.

## Pair (once)

On the desktop:

```bash
~/.local/bin/linkdesk init --name Desktop --color blue
```

It prints a pairing code like `KQ7M-X2PD-...`. On the laptop:

```bash
~/.local/bin/linkdesk pair KQ7M-X2PD-... --name Laptop --color orange
```

Then **log out and back in on both machines**. GNOME only loads new extensions and
group memberships at login. LinkDesk then starts by itself every time you log in.

Check that everything works:

```bash
linkdesk doctor
```

The machines find each other automatically. If they don't (some routers block that),
give one of them the other's address: `linkdesk init ... --peer 192.168.1.22`, or edit
`peer_host` in `~/.config/linkdesk/config.json`.

## Arrange the screens

Click the two-screens icon in the top bar, then **Arrange screens…** (or run
`linkdesk arrange`). Drag the other machine's screen to where it sits on your desk,
like in GNOME's Displays settings, and click **Apply**. The blue line shows the stretch
of edge the cursor crosses. Both machines update.

## Headphones

Tell LinkDesk where the headphones are plugged in, from the top-bar menu
(**Headphones**) or:

```bash
linkdesk headphones here     # on the machine with the headphones
```

While the cursor is on the other machine, its sound is sent to the headphones and the
headphone machine's own apps are muted. Move the cursor back and it switches back.
`linkdesk headphones off` turns this off.

## Using it

| | |
|---|---|
| Move to the other screen | Push the cursor through the shared edge |
| Bring the cursor home | **Ctrl + Alt + Shift + Esc** on this machine's keyboard |
| Status | `linkdesk status`, or the top-bar menu |
| Logs | `journalctl --user -u linkdesk -f` |
| Restart | `systemctl --user restart linkdesk` |

The cursor never crosses while a mouse button is held, so drags stay on their own screen.

Cursor style: set `"cursor": {"style": "label"}` in `~/.config/linkdesk/config.json` to
keep GNOME's normal cursor (with its text and resize shapes) and only add the name tag.
The default `"full"` draws the colored arrow from the mockup.

## Smoother over Wi-Fi

Wi-Fi power saving adds latency spikes that make the cursor stutter. On the laptop,
while plugged in:

```bash
sudo iw dev "$(iw dev | awk '/Interface/{print $2; exit}')" power_save off
```

A cable on either machine helps most.

## Security

- Only a machine with the pairing code can connect. Traffic (including keystrokes) is
  encrypted with TLS using a key derived from the code. `linkdesk init --force` makes a
  new code.
- Install puts your user in the `input` group, which lets programs running as you read
  keyboards directly. `uninstall.sh` removes it.
- Power and sleep keys are never sent across.

## How it works

```
 Desktop                                      Laptop
 ┌───────────────────────┐   TLS over LAN    ┌───────────────────────┐
 │ linkdesk daemon       │◀────────────────▶│ linkdesk daemon       │
 │  · evdev: grab+forward│  input events,    │  · uinput: virtual    │
 │  · uinput: replay     │  focus handover,  │    copies of desktop's│
 │  · audio stream       │  audio            │    keyboard & mouse   │
 │        ▲ D-Bus        │                   │        ▲ D-Bus        │
 │ GNOME Shell extension │                   │ GNOME Shell extension │
 │  edge watch, warp,    │                   │  edge watch, warp,    │
 │  labeled cursor       │                   │  labeled cursor       │
 └───────────────────────┘                   └───────────────────────┘
```

- `linkdesk/daemon.py`: connection, which screen has the cursor, handover.
- `linkdesk/inputs.py`: reading, grabbing and forwarding devices; virtual copies.
- `linkdesk/net.py`: encrypted framing, discovery.
- `linkdesk/audio.py`: headphones follow the cursor (pactl/parec/pacat).
- `linkdesk/layout.py`: screen arrangement math.
- `extension/`: GNOME Shell extension (pointer position, edge zones, cursor overlay).

## Development

```bash
python3 -m unittest discover -s tests          # unit + two-daemon loopback tests
python3 tests/headless/run_two_shells.py /tmp/shots
```

The second command boots two private headless GNOME Shells (1920×1080 and 1366×768),
runs the real extension and daemon in each, moves the cursor across, and saves
screenshots. It does not touch your logged-in session.

## Not yet

- Clipboard sharing, drag-and-drop of files.
- Game controllers and drawing tablets stay on their own machine.
- More than two machines.
