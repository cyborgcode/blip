"""Local input capture (evdev) and virtual mirror devices (uinput).

While the cursor is on this machine, local keyboards/mice/touchpads are only *watched*
(the desktop keeps getting them normally). When the cursor moves to the other machine,
they are grabbed exclusively and their raw events are sent across, where an identical
virtual device replays them. Because the other machine sees a real-looking keyboard,
mouse or touchpad, its own settings apply: keyboard layout, pointer acceleration,
tap-to-click, two-finger scrolling and gestures all keep working.
"""

import logging
import os
import select
import threading
import time

try:
    import evdev
    from evdev import ecodes as E
except ImportError:  # handled by `linkdesk doctor` / daemon startup
    evdev = None
    E = None

log = logging.getLogger('linkdesk.inputs')

KEYBOARD, POINTER, TOUCHPAD = 'keyboard', 'pointer', 'touchpad'
MIRROR_PREFIX = 'LinkDesk '
MIRROR_PHYS = 'linkdesk/virtual'


def _consts():
    letters = set(range(E.KEY_Q, E.KEY_P + 1)) | set(range(E.KEY_A, E.KEY_L + 1)) | set(range(E.KEY_Z, E.KEY_M + 1))
    media = {E.KEY_VOLUMEUP, E.KEY_VOLUMEDOWN, E.KEY_MUTE, E.KEY_PLAYPAUSE, E.KEY_NEXTSONG,
             E.KEY_PREVIOUSSONG, E.KEY_STOPCD, E.KEY_PLAY, E.KEY_PAUSE}
    blocked = {E.KEY_POWER, E.KEY_SLEEP, E.KEY_SUSPEND, E.KEY_WAKEUP}
    joystick = set(range(E.BTN_JOYSTICK, E.BTN_JOYSTICK + 16)) | set(range(E.BTN_GAMEPAD, E.BTN_GAMEPAD + 16))
    return letters, media, blocked, joystick


def classify(dev):
    """Return KEYBOARD/POINTER/TOUCHPAD for devices worth sharing, else None."""
    if dev.name.startswith(MIRROR_PREFIX) or (dev.phys or '').startswith('linkdesk'):
        return None
    letters, media, blocked, joystick = _consts()
    caps = dev.capabilities()
    props = set(dev.input_props())
    keys = set(caps.get(E.EV_KEY, []))
    rel = set(caps.get(E.EV_REL, []))
    absc = set(caps.get(E.EV_ABS, []))
    if E.INPUT_PROP_DIRECT in props:          # touchscreens, pen displays: stay local
        return None
    if keys & joystick:                       # game controllers: stay local for now
        return None
    if E.ABS_MT_POSITION_X in absc and (E.BTN_TOOL_FINGER in keys or E.INPUT_PROP_POINTER in props) \
            and E.BTN_TOOL_PEN not in keys:
        return TOUCHPAD
    if E.REL_X in rel and E.REL_Y in rel:
        return POINTER
    if (keys & blocked) and not (keys & letters):  # power/lid/hotkey buttons: never share
        return None
    if keys & letters or keys & media:
        return KEYBOARD
    return None


_FWD_TYPES = None


def _forward_types():
    global _FWD_TYPES
    if _FWD_TYPES is None:
        _FWD_TYPES = frozenset((E.EV_SYN, E.EV_KEY, E.EV_REL, E.EV_ABS, E.EV_MSC))
    return _FWD_TYPES


def describe(dev, dev_id, kind):
    """A JSON-able description used by the other machine to build a mirror device."""
    _, _, blocked, _ = _consts()
    caps = {}
    for etype, codes in dev.capabilities(absinfo=True).items():
        if etype not in (E.EV_KEY, E.EV_REL, E.EV_ABS, E.EV_MSC):
            continue
        if etype == E.EV_ABS:
            caps[str(etype)] = [[c, list(ai)] for c, ai in codes]
        elif etype == E.EV_KEY:
            caps[str(etype)] = [c for c in codes if c not in blocked]
        else:
            caps[str(etype)] = list(codes)
    info = dev.info
    return {
        'id': dev_id, 'name': dev.name, 'kind': kind,
        'bus': info.bustype, 'vendor': info.vendor, 'product': info.product, 'version': info.version,
        'props': list(dev.input_props()), 'caps': caps,
    }


class _DevState:
    """Tracks pressed keys and multitouch slots of one device from its event stream."""

    def __init__(self):
        self.keys = set()
        self.slot = 0
        self.slots = {}      # slot -> {abs_code: value}
        self.absv = {}       # non-MT absolute axes (ABS_X, ABS_Y, ABS_PRESSURE, ...)

    def apply(self, etype, code, value):
        if etype == E.EV_KEY:
            if value:
                self.keys.add(code)
            else:
                self.keys.discard(code)
        elif etype == E.EV_ABS:
            if code == E.ABS_MT_SLOT:
                self.slot = value
            elif E.ABS_MT_SLOT < code <= E.ABS_MT_TOOL_Y:
                self.slots.setdefault(self.slot, {})[code] = value
            else:
                self.absv[code] = value

    def touching(self):
        return any(s.get(E.ABS_MT_TRACKING_ID, -1) != -1 for s in self.slots.values())

    def snapshot(self):
        """Events that bring a fresh mirror of this device to the current state."""
        evs = []
        for s in sorted(self.slots):
            st = self.slots[s]
            evs.append((E.EV_ABS, E.ABS_MT_SLOT, s))
            tid = st.get(E.ABS_MT_TRACKING_ID, -1)
            if tid != -1:
                evs.append((E.EV_ABS, E.ABS_MT_TRACKING_ID, tid))
            for code, val in sorted(st.items()):
                if code != E.ABS_MT_TRACKING_ID:
                    evs.append((E.EV_ABS, code, val))
        if self.slots:
            evs.append((E.EV_ABS, E.ABS_MT_SLOT, self.slot))
        for code, val in sorted(self.absv.items()):
            evs.append((E.EV_ABS, code, val))
        for k in sorted(self.keys):
            evs.append((E.EV_KEY, k, 1))
        evs.append((E.EV_SYN, E.SYN_REPORT, 0))
        return evs

    def release_events(self):
        """Events that lift every finger and release every key."""
        evs = []
        for s in sorted(self.slots):
            if self.slots[s].get(E.ABS_MT_TRACKING_ID, -1) != -1:
                evs.append((E.EV_ABS, E.ABS_MT_SLOT, s))
                evs.append((E.EV_ABS, E.ABS_MT_TRACKING_ID, -1))
        for k in sorted(self.keys):
            evs.append((E.EV_KEY, k, 0))
        if evs:
            evs.append((E.EV_SYN, E.SYN_REPORT, 0))
        return evs


class LocalDevice:
    def __init__(self, dev, dev_id, kind):
        self.dev = dev
        self.id = dev_id
        self.kind = kind
        self.state = _DevState()
        self.grabbed = False
        self.pending = False     # waiting for keys/fingers to lift before grabbing
        self.frame = []
        try:
            for k in dev.active_keys():
                self.state.keys.add(k)
        except OSError:
            pass

    def busy(self):
        return bool(self.state.keys) or self.state.touching()


class InputManager(threading.Thread):
    """Owns all local input devices. Runs its own thread.

    Callbacks (called on this thread, must be quick):
      on_frame(dev_id, events)      events to forward while in remote mode
      on_local_activity()           a local device was used while in local mode
      on_devices(added, removed)    device list changed (added: descriptions, removed: ids)
      on_hotkey()                   Ctrl+Alt+Shift+Esc pressed while in remote mode
    """

    RESCAN_SECONDS = 2.0

    def __init__(self, on_frame, on_local_activity, on_devices, on_hotkey):
        super().__init__(name='ld-input', daemon=True)
        self.on_frame = on_frame
        self.on_local_activity = on_local_activity
        self.on_devices = on_devices
        self.on_hotkey = on_hotkey
        self.devices = {}          # fd -> LocalDevice
        self._paths = {}           # path -> LocalDevice
        self._next_id = 1
        self._lock = threading.Lock()
        self._mode = 'local'
        self._want_mode = 'local'
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        self._stop = False

    # --- API for other threads ------------------------------------------
    def set_mode(self, mode):
        """'local' (devices go to this desktop) or 'remote' (grab and forward)."""
        self._want_mode = mode
        os.write(self._wake_w, b'm')

    def describe_all(self):
        with self._lock:
            return [describe(d.dev, d.id, d.kind) for d in self.devices.values()]

    def any_button_down(self):
        with self._lock:
            for d in self.devices.values():
                if d.kind in (POINTER, TOUCHPAD) and any(
                        k in (E.BTN_LEFT, E.BTN_RIGHT, E.BTN_MIDDLE) for k in d.state.keys):
                    return True
        return False

    def stop(self):
        self._stop = True
        os.write(self._wake_w, b'q')

    # --- thread ----------------------------------------------------------
    def run(self):
        self._rescan()
        next_scan = time.monotonic() + self.RESCAN_SECONDS
        while not self._stop:
            fds = list(self.devices.keys()) + [self._wake_r]
            timeout = max(0.0, next_scan - time.monotonic())
            try:
                ready, _, _ = select.select(fds, [], [], timeout)
            except (OSError, ValueError):
                ready = []
                self._drop_dead()
            for fd in ready:
                if fd == self._wake_r:
                    try:
                        os.read(self._wake_r, 64)
                    except BlockingIOError:
                        pass
                    continue
                d = self.devices.get(fd)
                if d:
                    self._read(d)
            if self._want_mode != self._mode:
                self._apply_mode(self._want_mode)
            if time.monotonic() >= next_scan:
                self._rescan()
                next_scan = time.monotonic() + self.RESCAN_SECONDS
        self._apply_mode('local')
        for d in list(self.devices.values()):
            try:
                d.dev.close()
            except OSError:
                pass

    def _rescan(self):
        try:
            paths = set(evdev.list_devices())
        except OSError:
            paths = set()
        added, removed = [], []
        for path in sorted(paths - set(self._paths)):
            try:
                dev = evdev.InputDevice(path)
            except OSError:
                continue  # no permission or vanished
            kind = classify(dev)
            if not kind:
                dev.close()
                self._paths[path] = None
                continue
            d = LocalDevice(dev, self._next_id, kind)
            self._next_id += 1
            with self._lock:
                self.devices[dev.fd] = d
            self._paths[path] = d
            added.append(describe(dev, d.id, kind))
            log.info('using %s: %s (%s)', kind, dev.name, path)
            if self._mode == 'remote':
                self._start_forwarding(d)
        for path in set(self._paths) - paths:
            d = self._paths.pop(path)
            if d:
                removed.append(d.id)
                self._remove(d)
        if added or removed:
            self.on_devices(added, removed)

    def _remove(self, d):
        with self._lock:
            self.devices.pop(d.dev.fd, None)
        try:
            d.dev.close()
        except OSError:
            pass

    def _drop_dead(self):
        for fd, d in list(self.devices.items()):
            try:
                os.fstat(fd)
            except OSError:
                self._remove(d)

    def _read(self, d):
        try:
            for ev in d.dev.read():
                self._event(d, ev.type, ev.code, ev.value)
        except BlockingIOError:
            pass
        except OSError:
            # Unplugged; the next rescan reports it.
            path = next((p for p, x in self._paths.items() if x is d), None)
            if path:
                del self._paths[path]
                self.on_devices([], [d.id])
            self._remove(d)

    def _event(self, d, etype, code, value):
        if etype == E.EV_SYN:
            if code == E.SYN_DROPPED:
                d.frame = []
                try:
                    d.state.keys = set(d.dev.active_keys())
                except OSError:
                    pass
                return
            if code == E.SYN_REPORT:
                frame, d.frame = d.frame, []
                frame.append((etype, code, value))
                self._frame(d, frame)
                return
        if etype in _forward_types():
            d.frame.append((etype, code, value))

    def _frame(self, d, frame):
        for etype, code, value in frame:
            d.state.apply(etype, code, value)

        if self._mode != 'remote':
            self.on_local_activity()
            return

        if d.kind == KEYBOARD and self._hotkey_pressed(frame):
            self.on_hotkey()
            return

        if d.grabbed:
            self._forward(d, frame)
        elif d.pending:
            if d.kind == TOUCHPAD:
                self._forward(d, frame)
            if not d.busy():
                self._grab(d)
        else:
            # Device could not be grabbed (e.g. another program holds it).
            pass

    def _hotkey_pressed(self, frame):
        if not any(t == E.EV_KEY and c == E.KEY_ESC and v == 1 for t, c, v in frame):
            return False
        held = set()
        with self._lock:
            for d in self.devices.values():
                held |= d.state.keys
        return ((E.KEY_LEFTCTRL in held or E.KEY_RIGHTCTRL in held)
                and (E.KEY_LEFTALT in held or E.KEY_RIGHTALT in held)
                and (E.KEY_LEFTSHIFT in held or E.KEY_RIGHTSHIFT in held))

    def _forward(self, d, frame):
        _, _, blocked, _ = _consts()
        out = [(t, c, v) for (t, c, v) in frame
               if not (t == E.EV_KEY and (v == 2 or c in blocked))]
        if len(out) > 1 or (out and out[0][0] != E.EV_SYN):
            self.on_frame(d.id, out)

    def _grab(self, d):
        try:
            d.dev.grab()
            d.grabbed = True
        except OSError as e:
            log.warning('could not grab %s: %s', d.dev.name, e)
            d.grabbed = False
        d.pending = False

    def _start_forwarding(self, d):
        if d.kind == TOUCHPAD:
            # Re-sync the mirror (slot positions, fingers already down) before streaming,
            # so a swipe that pushes the cursor over the edge keeps going on the other side.
            self.on_frame(d.id, d.state.snapshot())
        if d.busy():
            d.pending = True   # grab once keys/fingers are released
        else:
            self._grab(d)

    def _apply_mode(self, mode):
        self._mode = mode
        for d in list(self.devices.values()):
            if mode == 'remote':
                self._start_forwarding(d)
            else:
                if d.grabbed:
                    try:
                        d.dev.ungrab()
                    except OSError:
                        pass
                d.grabbed = False
                d.pending = False


class Mirror:
    """A virtual copy of one of the other machine's input devices."""

    def __init__(self, desc, owner_name):
        _, _, blocked, _ = _consts()
        allowed = (E.EV_KEY, E.EV_REL, E.EV_ABS, E.EV_MSC)
        events = {}
        for etype_s, codes in desc['caps'].items():
            etype = int(etype_s)
            if etype not in allowed:
                continue
            if etype == E.EV_ABS:
                events[etype] = [(int(c), evdev.AbsInfo(*[int(x) for x in ai])) for c, ai in codes]
            elif etype == E.EV_KEY:
                events[etype] = [int(c) for c in codes if int(c) not in blocked]
            else:
                events[etype] = [int(c) for c in codes]
        self._allowed = frozenset(allowed + (E.EV_SYN,))
        self._blocked = blocked
        name = ('%s%s: %s' % (MIRROR_PREFIX, owner_name, desc['name']))[:79]
        self.kind = desc['kind']
        self.name = name
        self.state = _DevState()
        self._lock = threading.Lock()
        self.ui = evdev.UInput(events=events, name=name, vendor=desc['vendor'], product=desc['product'],
                               version=desc['version'], bustype=desc['bus'], phys=MIRROR_PHYS,
                               input_props=desc.get('props') or None)

    def write(self, events):
        with self._lock:
            for etype, code, value in events:
                if etype not in self._allowed or (etype == E.EV_SYN and code == E.SYN_DROPPED) \
                        or (etype == E.EV_KEY and code in self._blocked):
                    continue
                self.state.apply(etype, code, value)
                self.ui.write(etype, code, value)
            if events and events[-1][0] != E.EV_SYN:
                self.ui.write(E.EV_SYN, E.SYN_REPORT, 0)

    def buttons_down(self):
        return any(k in (E.BTN_LEFT, E.BTN_RIGHT, E.BTN_MIDDLE) for k in self.state.keys)

    def reset(self):
        """Release everything held on this virtual device."""
        with self._lock:
            evs = self.state.release_events()
            for etype, code, value in evs:
                self.state.apply(etype, code, value)
                self.ui.write(etype, code, value)

    def close(self):
        try:
            self.reset()
        except OSError:
            pass
        try:
            self.ui.close()
        except OSError:
            pass


class NullInputs:
    """Stand-in used with `linkdesk run --no-input` (testing the network/overlay only)."""

    def start(self):
        pass

    def stop(self):
        pass

    def set_mode(self, mode):
        self.mode = mode

    def describe_all(self):
        return []

    def any_button_down(self):
        return False


class NullMirror:
    def __init__(self, desc, owner_name):
        self.kind = desc.get('kind')

    def write(self, events):
        pass

    def buttons_down(self):
        return False

    def reset(self):
        pass

    def close(self):
        pass


def check_access():
    """Returns a list of human-readable problems, empty if input access works."""
    problems = []
    if evdev is None:
        return ['python3-evdev is not installed (sudo apt install python3-evdev)']
    try:
        fd = os.open('/dev/uinput', os.O_WRONLY)
        os.close(fd)
    except OSError as e:
        problems.append('cannot open /dev/uinput (%s) - run install.sh, then log out and back in' % e.strerror)
    readable = 0
    for path in evdev.list_devices():
        try:
            fd = os.open(path, os.O_RDONLY)
            os.close(fd)
            readable += 1
        except OSError:
            pass
    if readable == 0:
        problems.append('cannot read /dev/input/event* - your user must be in the "input" group '
                        '(install.sh adds it; log out and back in)')
    return problems
