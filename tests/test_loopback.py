"""Two services talking over 127.0.0.1 with a fake GNOME Shell helper.

Covers: TLS pairing, settings sync, both cursors crossing (also at the same time),
input forwarding to the visitor, coming back through the edge, the bring-home hotkey,
clipboard sharing, sound settings and disconnect cleanup.
"""

import os
import socket
import tempfile
import threading
import time
import unittest

from gi.repository import GLib

from blip import config as C
from blip.service import Service, idle

TEXT = 'text/plain;charset=utf-8'


class FakeShell:
    def __init__(self, w, h):
        self.available = True
        self.version = 2
        self.monitors = [{'x': 0, 'y': 0, 'width': w, 'height': h, 'scale': 1}]
        self.zones, self.status, self.captures = [], None, []
        self.visitor, self.vevents, self.vleaves, self.clip = None, [], 0, []

    def get_layout(self):
        return {'monitors': self.monitors, 'primary': 0}

    def set_zones(self, zones):
        self.zones = zones

    def set_status(self, st):
        self.status = st

    def capture(self, on, x=-1, y=-1):
        self.captures.append((on, x, y))

    def visitor_enter(self, name, color, x, y):
        self.visitor = (name, color, x, y)

    def visitor_events(self, events):
        self.vevents.extend(tuple(e) for e in events)

    def visitor_leave(self):
        self.vleaves += 1
        self.visitor = None

    def set_clipboard(self, mime, data):
        self.clip.append((mime, data))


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
        cfg['shared'] = {'layout': layout, 'headphones': None, 'listen': None, 'ts': ts}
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
        os.environ['BLIP_CONFIG_DIR'] = cls._tmp.name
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
        self.desk = Service(self.desk_cfg, shell=FakeShell(1920, 1080), enable_audio=False, enable_discovery=False)
        self.lap = Service(self.lap_cfg, shell=FakeShell(1366, 768), enable_audio=False, enable_discovery=False)
        on_main(self.desk.start)
        on_main(self.lap.start)

    def tearDown(self):
        for s in (getattr(self, 'desk', None), getattr(self, 'lap', None)):
            if s:
                on_main(s.shutdown)

    def test_two_cursors(self):
        self.start_pair()
        desk, lap = self.desk, self.lap
        self.assertTrue(wait_for(lambda: desk.linked() and lap.linked()), 'did not connect')

        # The laptop adopted the newer arrangement, mirrored to its point of view.
        self.assertTrue(wait_for(lambda: lap.shared()['layout'] == {'side': 'left', 'offset': -100}))
        self.assertTrue(wait_for(lambda: desk.shell.zones and lap.shell.zones))
        z = desk.shell.zones[0]
        self.assertEqual((z['x0'], z['y0'], z['x1'], z['y1']), (1919, 100, 1920, 868))
        self.assertTrue(desk.shell.status['connected'])
        self.assertEqual(desk.shell.status['peer']['name'], 'Laptop')

        # The desktop cursor reaches its right edge: it appears on the laptop as a visitor.
        on_main(lambda: desk.on_zone_hit(1919, 500))
        self.assertTrue(wait_for(lambda: lap.shell.visitor == ('Desktop', '#2f7de1', 2, 400)), lap.shell.visitor)
        self.assertTrue(desk.away)
        self.assertTrue(wait_for(lambda: lap.visitor and lap.shell.status['visitor']))

        # Desktop mouse/keyboard input reaches the visitor, in order.
        events = [(1, 0, 5.0, -3.0), (2, 1, 1.0, 0.0), (2, 1, 0.0, 0.0), (5, 30, 1.0, 0.0), (5, 30, 0.0, 0.0)]
        on_main(lambda: desk.on_local_events(events))
        self.assertTrue(wait_for(lambda: lap.shell.vevents == events), lap.shell.vevents)

        # The visitor reaches the laptop's left edge: the desktop cursor comes back.
        on_main(lambda: lap.on_visitor_zone_hit(0, 400))
        self.assertTrue(wait_for(lambda: desk.shell.captures[-1:] == [(False, 1917, 500)]), desk.shell.captures)
        self.assertFalse(desk.away)
        self.assertFalse(lap.visitor)
        self.assertEqual(lap.shell.vleaves, 1)

        # Both cursors cross at the same time: each screen has the other's cursor.
        on_main(lambda: desk.on_zone_hit(1919, 300))
        on_main(lambda: lap.on_zone_hit(0, 200))
        self.assertTrue(wait_for(lambda: lap.shell.visitor and desk.shell.visitor))
        self.assertEqual(desk.shell.visitor, ('Laptop', '#e0613a', 1917, 300))
        self.assertTrue(desk.away and lap.away and desk.visitor and lap.visitor)

        # Ctrl+Alt+Shift+Esc on the laptop: its cursor comes home to the screen center.
        on_main(lambda: lap.on_action('home'))
        self.assertEqual(lap.shell.captures[-1], (False, 683, 384))
        self.assertTrue(wait_for(lambda: not desk.visitor))
        self.assertTrue(desk.away)           # the desktop cursor is still on the laptop

        # Clipboard: copy on the desktop, paste on the laptop. No echo back.
        on_main(lambda: desk.on_clipboard(TEXT, b'hello from the desktop'))
        self.assertTrue(wait_for(lambda: lap.shell.clip == [(TEXT, b'hello from the desktop')]), lap.shell.clip)
        on_main(lambda: lap.on_clipboard(TEXT, b'hello from the desktop'))
        time.sleep(0.5)
        self.assertEqual(desk.shell.clip, [])
        png = b'\x89PNG\r\n\x1a\n' + bytes(range(256)) * 400
        on_main(lambda: lap.on_clipboard('image/png', png))
        self.assertTrue(wait_for(lambda: desk.shell.clip == [('image/png', png)]))

        # Sound: headphones on the desktop; switch to hearing the laptop.
        on_main(lambda: desk.set_headphones('here'))
        self.assertTrue(wait_for(lambda: lap.shared()['headphones'] == desk.me and lap.shared()['listen'] == desk.me))
        on_main(lambda: lap.on_action('listen-toggle'))
        self.assertTrue(wait_for(lambda: desk.shared()['listen'] == lap.me))

        # Disconnect: the desktop cursor comes home, the visitor disappears on the laptop.
        on_main(lambda: desk.conn.close('test'))
        self.assertTrue(wait_for(lambda: not desk.linked() and not lap.linked()))
        self.assertTrue(wait_for(lambda: not desk.away), 'desktop cursor stayed away')
        self.assertEqual(desk.shell.captures[-1], (False, 960, 540))
        self.assertTrue(wait_for(lambda: lap.shell.visitor is None and not lap.visitor))
        self.assertTrue(wait_for(lambda: lap.shell.zones == [] and desk.shell.zones == []))

        # And they reconnect on their own.
        self.assertTrue(wait_for(lambda: desk.linked() and lap.linked(), timeout=10), 'no reconnect')

    def test_refuses_to_cross_when_not_connected(self):
        self.start_pair(code_b=C.new_pairing_code())
        time.sleep(3.5)
        self.assertFalse(self.desk.linked())
        self.assertFalse(self.lap.linked())
        on_main(lambda: self.desk.on_zone_hit(1919, 500))
        self.assertEqual(self.desk.shell.captures[-1], (False, 1911, 500))
        self.assertFalse(self.desk.away)


if __name__ == '__main__':
    unittest.main()
