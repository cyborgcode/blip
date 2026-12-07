"""Two daemons talking over 127.0.0.1 with fake shell/input/mirror backends.

Covers: TLS pairing, settings sync, device mirroring, edge handover in both directions,
event forwarding, the pull-here hotkey, and disconnect cleanup.
"""

import os
import socket
import tempfile
import threading
import time
import unittest

from gi.repository import GLib

from linkdesk import config as C
from linkdesk.daemon import Daemon, idle

E_KEY, E_REL, E_SYN = 1, 2, 0


class FakeShell:
    def __init__(self, w, h):
        self.available = True
        self.monitors = [{'x': 0, 'y': 0, 'width': w, 'height': h, 'scale': 1}]
        self.warps, self.zones, self.cursor, self.status = [], [], None, None

    def get_layout(self):
        return {'monitors': self.monitors}

    def warp(self, x, y):
        self.warps.append((x, y))

    def set_zones(self, zones):
        self.zones = zones

    def set_cursor(self, state):
        self.cursor = state

    def set_status(self, st):
        self.status = st


class FakeInputs:
    def __init__(self, devices):
        self.devices = devices
        self.mode = 'local'

    def start(self):
        pass

    def stop(self):
        pass

    def set_mode(self, mode):
        self.mode = mode

    def describe_all(self):
        return self.devices

    def any_button_down(self):
        return False


class FakeMirror:
    instances = []

    def __init__(self, desc, owner):
        self.desc, self.owner = desc, owner
        self.frames, self.resets, self.closed = [], 0, False
        FakeMirror.instances.append(self)

    def write(self, events):
        self.frames.append(events)

    def buttons_down(self):
        return False

    def reset(self):
        self.resets += 1

    def close(self):
        self.closed = True


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


def make_cfg(name, color, code, port, peer=None, layout=None, ts=0.0):
    cfg = C._merge(C.DEFAULTS, {})
    cfg.update({'node_id': name.lower() + '0000', 'name': name, 'color': color, 'code': code, 'port': port,
                'peer_host': peer})
    if layout:
        cfg['shared'] = {'layout': layout, 'headphones': None, 'ts': ts}
    return cfg


def wait_for(pred, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def on_main(fn):
    done = threading.Event()
    out = {}

    def run():
        out['v'] = fn()
        done.set()
    idle(run)
    done.wait(5)
    return out.get('v')


class LoopbackTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        os.environ['LINKDESK_CONFIG_DIR'] = cls._tmp.name
        cls.loop = GLib.MainLoop()
        cls.thread = threading.Thread(target=cls.loop.run, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.loop.quit()
        cls._tmp.cleanup()

    def start_pair(self, code_b=None):
        code = C.new_pairing_code()
        pa, pb = free_port(), free_port()
        self.desk_cfg = make_cfg('Desktop', '#2f7de1', code, pa, layout={'side': 'right', 'offset': 100}, ts=10.0)
        self.lap_cfg = make_cfg('Laptop', '#e0613a', code_b or code, pb, peer='127.0.0.1:%d' % pa)
        mouse = {'id': 1, 'kind': 'pointer', 'name': 'Mouse', 'bus': 3, 'vendor': 1, 'product': 2,
                 'version': 1, 'props': [], 'caps': {'2': [0, 1]}}
        touchpad = {'id': 1, 'kind': 'touchpad', 'name': 'Touchpad', 'bus': 0x18, 'vendor': 3, 'product': 4,
                    'version': 1, 'props': [0], 'caps': {}}
        self.desk = Daemon(self.desk_cfg, shell=FakeShell(1920, 1080), inputs=FakeInputs([mouse]),
                           mirror_factory=FakeMirror, enable_audio=False, enable_discovery=False, export_dbus=False)
        self.lap = Daemon(self.lap_cfg, shell=FakeShell(1366, 768), inputs=FakeInputs([touchpad]),
                          mirror_factory=FakeMirror, enable_audio=False, enable_discovery=False, export_dbus=False)
        on_main(self.desk.start)
        on_main(self.lap.start)

    def tearDown(self):
        for d in (getattr(self, 'desk', None), getattr(self, 'lap', None)):
            if d:
                on_main(d._shutdown)

    def test_full_flow(self):
        FakeMirror.instances.clear()
        self.start_pair()
        self.assertTrue(wait_for(lambda: self.desk.linked() and self.lap.linked()), 'did not connect')

        # Laptop adopted the newer arrangement, mirrored to its point of view.
        self.assertTrue(wait_for(lambda: self.lap.shared()['layout'] == {'side': 'left', 'offset': -100}))
        # Each side built a virtual copy of the other's device.
        self.assertTrue(wait_for(lambda: len(self.desk.mirrors) == 1 and len(self.lap.mirrors) == 1))
        self.assertEqual(self.lap.mirrors[1].desc['name'], 'Mouse')
        self.assertEqual(self.desk.mirrors[1].desc['name'], 'Touchpad')
        # Both cursors show their own label; edges armed.
        self.assertTrue(wait_for(lambda: self.lap.shell.zones and self.desk.shell.zones))
        self.assertEqual(self.desk.shell.cursor['label'], 'Desktop')
        z = self.desk.shell.zones[0]
        self.assertEqual((z['x0'], z['y0'], z['x1'], z['y1']), (1919, 100, 1920, 868))

        # Desktop mouse pushes the cursor over its right edge.
        on_main(lambda: self.desk._on_zone_hit(z['id'], 1919, 500))
        self.assertTrue(wait_for(lambda: self.lap.shell.warps == [(2, 400)]), self.lap.shell.warps)
        self.assertEqual(self.desk.inputs.mode, 'remote')
        self.assertEqual(self.lap.inputs.mode, 'local')
        self.assertEqual(self.desk.shell.cursor, {'mode': 'hidden'})
        self.assertTrue(wait_for(lambda: self.lap.shell.cursor.get('label') == 'Desktop'))
        self.assertEqual(self.lap.shell.cursor['color'], '#2f7de1')
        self.assertEqual(self.desk.shell.zones, [])

        # Desktop mouse events land on the laptop's virtual mouse.
        frame = [(E_REL, 0, 5), (E_REL, 1, -3), (E_SYN, 0, 0)]
        self.desk._on_local_frame(1, frame)
        self.assertTrue(wait_for(lambda: self.lap.mirrors[1].frames == [frame]))

        # The laptop's own touchpad takes over: label switches to Laptop.
        self.lap._on_local_activity()
        self.assertTrue(wait_for(lambda: self.lap.shell.cursor.get('label') == 'Laptop'))

        # Cursor goes back across the laptop's left edge.
        lz = self.lap.shell.zones[0]
        on_main(lambda: self.lap._on_zone_hit(lz['id'], 0, 400))
        self.assertTrue(wait_for(lambda: self.desk.shell.warps == [(1917, 500)]), self.desk.shell.warps)
        self.assertTrue(wait_for(lambda: self.lap.inputs.mode == 'remote' and self.desk.inputs.mode == 'local'))
        # It was the laptop's touchpad that pushed it, so the desktop shows the Laptop label.
        self.assertTrue(wait_for(lambda: self.desk.shell.cursor.get('label') == 'Laptop'))
        # The laptop's virtual copy of the desktop mouse was released when the cursor left the laptop.
        self.assertGreaterEqual(self.lap.mirrors[1].resets, 1)

        # Ctrl+Alt+Shift+Esc on the laptop pulls the cursor back there.
        on_main(self.lap._pull_here)
        self.assertTrue(wait_for(lambda: self.lap.focus_owner == self.lap.me and self.desk.focus_owner == self.lap.me))
        self.assertTrue(wait_for(lambda: self.desk.inputs.mode == 'remote'))

        # Disconnect: everything goes back to normal on both sides.
        on_main(lambda: self.desk.conn.close('test'))
        self.assertTrue(wait_for(lambda: not self.desk.linked() and not self.lap.linked()))
        self.assertTrue(wait_for(lambda: self.lap.shell.cursor == {'mode': 'off'}
                                 and self.desk.shell.cursor == {'mode': 'off'}))
        self.assertEqual(self.desk.inputs.mode, 'local')
        self.assertEqual(self.lap.inputs.mode, 'local')
        self.assertTrue(all(m.closed for m in FakeMirror.instances))

        # And it reconnects on its own.
        self.assertTrue(wait_for(lambda: self.desk.linked() and self.lap.linked(), timeout=10), 'no reconnect')

    def test_wrong_code_is_rejected(self):
        self.start_pair(code_b=C.new_pairing_code())
        time.sleep(3.5)
        self.assertFalse(self.desk.linked())
        self.assertFalse(self.lap.linked())


if __name__ == '__main__':
    unittest.main()
