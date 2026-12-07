"""Input capture logic with simulated evdev devices (needs python3-evdev for the constants)."""

import collections
import unittest

try:
    from evdev import ecodes as E
    from linkdesk import inputs as I
except ImportError:  # pragma: no cover
    E = None

Info = collections.namedtuple('Info', 'bustype vendor product version')
AbsInfo = collections.namedtuple('AbsInfo', 'value min max fuzz flat resolution')


class FakeDev:
    _fd = 100

    def __init__(self, name, caps, props=(), phys='usb-1'):
        FakeDev._fd += 1
        self.fd = FakeDev._fd
        self.name, self.phys, self._caps, self._props = name, phys, caps, list(props)
        self.info = Info(3, 0x1234, 0x5678, 1)
        self.grabbed = False

    def capabilities(self, absinfo=False):
        out = {}
        for t, codes in self._caps.items():
            if t == E.EV_ABS:
                out[t] = [(c, AbsInfo(0, 0, 1000, 0, 0, 10)) for c in codes] if absinfo else list(codes)
            else:
                out[t] = list(codes)
        return out

    def input_props(self):
        return self._props

    def active_keys(self):
        return []

    def grab(self):
        self.grabbed = True

    def ungrab(self):
        self.grabbed = False


def keyboard():
    return FakeDev('Keyboard', {E.EV_KEY: list(range(1, 120)), E.EV_MSC: [E.MSC_SCAN]})


def mouse():
    return FakeDev('Mouse', {E.EV_KEY: [E.BTN_LEFT, E.BTN_RIGHT, E.BTN_MIDDLE], E.EV_REL: [E.REL_X, E.REL_Y, E.REL_WHEEL]})


def touchpad():
    return FakeDev('Touchpad', {
        E.EV_KEY: [E.BTN_LEFT, E.BTN_TOUCH, E.BTN_TOOL_FINGER, E.BTN_TOOL_DOUBLETAP],
        E.EV_ABS: [E.ABS_X, E.ABS_Y, E.ABS_MT_SLOT, E.ABS_MT_POSITION_X, E.ABS_MT_POSITION_Y, E.ABS_MT_TRACKING_ID],
    }, props=[E.INPUT_PROP_POINTER, E.INPUT_PROP_BUTTONPAD])


@unittest.skipIf(E is None, 'python3-evdev not installed')
class ClassifyTests(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(I.classify(keyboard()), I.KEYBOARD)
        self.assertEqual(I.classify(mouse()), I.POINTER)
        self.assertEqual(I.classify(touchpad()), I.TOUCHPAD)
        self.assertIsNone(I.classify(FakeDev('Power Button', {E.EV_KEY: [E.KEY_POWER]})))
        self.assertIsNone(I.classify(FakeDev('Touchscreen', {E.EV_KEY: [E.BTN_TOUCH], E.EV_ABS: [E.ABS_MT_POSITION_X]},
                                             props=[E.INPUT_PROP_DIRECT])))
        self.assertIsNone(I.classify(FakeDev('Pad', {E.EV_KEY: [E.BTN_SOUTH, E.BTN_EAST], E.EV_ABS: [E.ABS_X]})))
        self.assertIsNone(I.classify(FakeDev('LinkDesk Laptop: Mouse', mouse()._caps)))
        media = FakeDev('Consumer Control', {E.EV_KEY: [E.KEY_VOLUMEUP, E.KEY_VOLUMEDOWN, E.KEY_MUTE]})
        self.assertEqual(I.classify(media), I.KEYBOARD)

    def test_describe_drops_power_keys(self):
        d = FakeDev('Kbd', {E.EV_KEY: [E.KEY_A, E.KEY_POWER], E.EV_LED: [0], E.EV_SW: [0]})
        desc = I.describe(d, 7, I.KEYBOARD)
        self.assertEqual(desc['caps'], {str(E.EV_KEY): [E.KEY_A]})


@unittest.skipIf(E is None, 'python3-evdev not installed')
class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.sent, self.hot, self.activity = [], [], []
        self.m = I.InputManager(lambda i, ev: self.sent.append((i, ev)), lambda: self.activity.append(1),
                                lambda a, r: None, lambda: self.hot.append(1))
        self.kbd, self.mouse, self.tp = keyboard(), mouse(), touchpad()
        for i, (d, kind) in enumerate(((self.kbd, I.KEYBOARD), (self.mouse, I.POINTER), (self.tp, I.TOUCHPAD)), 1):
            self.m.devices[d.fd] = I.LocalDevice(d, i, kind)
        self.ld = {d.name: x for x in self.m.devices.values() for d in [x.dev]}

    def feed(self, dev, *events):
        ld = self.m.devices[dev.fd]
        for t, c, v in events:
            self.m._event(ld, t, c, v)
        self.m._event(ld, E.EV_SYN, E.SYN_REPORT, 0)

    def test_local_mode_only_watches(self):
        self.feed(self.mouse, (E.EV_REL, E.REL_X, 4))
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.activity), 1)
        self.assertFalse(self.mouse.grabbed)

    def test_remote_mode_grabs_and_forwards(self):
        self.m._apply_mode('remote')
        self.assertTrue(self.mouse.grabbed and self.kbd.grabbed and self.tp.grabbed)
        # Touchpad gets a resync snapshot first.
        self.assertEqual(self.sent[0][0], 3)
        self.sent.clear()
        self.feed(self.mouse, (E.EV_REL, E.REL_X, 4))
        self.assertEqual(self.sent, [(2, [(E.EV_REL, E.REL_X, 4), (E.EV_SYN, E.SYN_REPORT, 0)])])
        # Key auto-repeat (value 2) is not sent; the other side repeats on its own.
        self.sent.clear()
        self.feed(self.kbd, (E.EV_KEY, E.KEY_A, 2))
        self.assertEqual(self.sent, [])
        self.m._apply_mode('local')
        self.assertFalse(self.mouse.grabbed or self.kbd.grabbed or self.tp.grabbed)

    def test_held_key_delays_grab(self):
        self.feed(self.kbd, (E.EV_KEY, E.KEY_LEFTSHIFT, 1))
        self.m._apply_mode('remote')
        self.assertFalse(self.kbd.grabbed)          # Shift still down locally
        self.sent.clear()
        self.feed(self.kbd, (E.EV_KEY, E.KEY_B, 1))
        self.assertEqual(self.sent, [])             # not doubled on both machines
        self.feed(self.kbd, (E.EV_KEY, E.KEY_B, 0), (E.EV_KEY, E.KEY_LEFTSHIFT, 0))
        self.assertTrue(self.kbd.grabbed)

    def test_swipe_continues_across(self):
        # A finger is down and moving when the cursor crosses.
        self.feed(self.tp, (E.EV_ABS, E.ABS_MT_SLOT, 0), (E.EV_ABS, E.ABS_MT_TRACKING_ID, 42),
                  (E.EV_ABS, E.ABS_MT_POSITION_X, 500), (E.EV_ABS, E.ABS_MT_POSITION_Y, 300),
                  (E.EV_KEY, E.BTN_TOUCH, 1), (E.EV_KEY, E.BTN_TOOL_FINGER, 1))
        self.m._apply_mode('remote')
        snap = self.sent[-1][1]
        self.assertIn((E.EV_ABS, E.ABS_MT_TRACKING_ID, 42), snap)
        self.assertIn((E.EV_KEY, E.BTN_TOUCH, 1), snap)
        self.assertFalse(self.tp.grabbed)           # grabbed only after the finger lifts
        self.sent.clear()
        self.feed(self.tp, (E.EV_ABS, E.ABS_MT_POSITION_X, 520))
        self.assertEqual(self.sent[-1][1][0], (E.EV_ABS, E.ABS_MT_POSITION_X, 520))
        self.feed(self.tp, (E.EV_ABS, E.ABS_MT_TRACKING_ID, -1), (E.EV_KEY, E.BTN_TOUCH, 0),
                  (E.EV_KEY, E.BTN_TOOL_FINGER, 0))
        self.assertTrue(self.tp.grabbed)

    def test_hotkey(self):
        self.m._apply_mode('remote')
        self.feed(self.kbd, (E.EV_KEY, E.KEY_LEFTCTRL, 1))
        self.feed(self.kbd, (E.EV_KEY, E.KEY_LEFTALT, 1))
        self.feed(self.kbd, (E.EV_KEY, E.KEY_LEFTSHIFT, 1))
        self.sent.clear()
        self.feed(self.kbd, (E.EV_KEY, E.KEY_ESC, 1))
        self.assertEqual(self.hot, [1])
        self.assertEqual(self.sent, [])

    def test_mirror_release(self):
        st = I._DevState()
        for ev in ((E.EV_ABS, E.ABS_MT_SLOT, 1), (E.EV_ABS, E.ABS_MT_TRACKING_ID, 9), (E.EV_KEY, E.BTN_TOUCH, 1)):
            st.apply(*ev)
        rel = st.release_events()
        self.assertIn((E.EV_ABS, E.ABS_MT_TRACKING_ID, -1), rel)
        self.assertIn((E.EV_KEY, E.BTN_TOUCH, 0), rel)
        self.assertEqual(rel[-1], (E.EV_SYN, E.SYN_REPORT, 0))


if __name__ == '__main__':
    unittest.main()
