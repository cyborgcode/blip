#!/usr/bin/env python3
"""End-to-end check of Blip with two private, headless GNOME Shells on this computer.

Each shell gets its own D-Bus session, settings and Wayland socket, so nothing touches
the desktop you are logged into. The real Blip helper and the real Blip app run in both
(sound and network discovery off; the two apps find each other on 127.0.0.1). A small
test extension plays the part of each computer's own mouse and keyboard, and a GTK
window on the laptop records the clicks and typing that arrive there.

    python3 tests/headless/run_two_shells.py /tmp/blip-shots
"""

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

from gi.repository import Gio, GLib

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
UUID = 'blip-helper@cyborgcode.github.io'
HELPER = os.path.join(REPO, 'helper', UUID)
DRIVER = os.path.join(HERE, 'bliptest@local')
TARGET = os.path.join(HERE, 'target.py')

APP = 'io.github.cyborgcode.Blip'
SVC = (APP, '/io/github/cyborgcode/Blip/Service', 'io.github.cyborgcode.Blip.Service')
SHELL = ('io.github.cyborgcode.Blip.Shell', '/io/github/cyborgcode/Blip/Shell', 'io.github.cyborgcode.Blip.Shell')
TEST = ('io.bliptest', '/io/bliptest', 'io.bliptest')

KEY = {'h': 35, 'i': 23, 'o': 24, 'k': 37, 'esc': 1, 'ctrl': 29, 'alt': 56, 'shift': 42}


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Session:
    def __init__(self, name, size, root, port, settings=''):
        self.name, self.size, self.port = name, size, port
        self.dir = os.path.join(root, name)
        ext_dir = os.path.join(self.dir, 'data', 'gnome-shell', 'extensions')
        os.makedirs(ext_dir)
        shutil.copytree(HELPER, os.path.join(ext_dir, UUID),
                        ignore=shutil.ignore_patterns('gschemas.compiled'))
        subprocess.run(['glib-compile-schemas', os.path.join(ext_dir, UUID, 'schemas')], check=True)
        shutil.copytree(DRIVER, os.path.join(ext_dir, 'bliptest@local'))
        kf = os.path.join(self.dir, 'config', 'glib-2.0', 'settings')
        os.makedirs(kf)
        with open(os.path.join(kf, 'keyfile'), 'w') as f:
            f.write("[org/gnome/shell]\n"
                    "enabled-extensions=['%s', 'bliptest@local']\n"
                    "disable-user-extensions=false\n"
                    "welcome-dialog-last-shown-version='999'\n" % UUID + settings)
        self.display = 'blip-%s-0' % name.lower()
        env = {k: v for k, v in os.environ.items()
               if k not in ('DISPLAY', 'WAYLAND_DISPLAY', 'DBUS_SESSION_BUS_ADDRESS', 'GNOME_SETUP_DISPLAY')}
        env.update({'XDG_DATA_HOME': os.path.join(self.dir, 'data'),
                    'XDG_CONFIG_HOME': os.path.join(self.dir, 'config'),
                    'XDG_CACHE_HOME': os.path.join(self.dir, 'cache'),
                    'XDG_STATE_HOME': os.path.join(self.dir, 'state'),
                    'GSETTINGS_BACKEND': 'keyfile'})
        addr_file = os.path.join(self.dir, 'bus')
        self.log = open(os.path.join(self.dir, 'shell.log'), 'w')
        cmd = ('echo "$DBUS_SESSION_BUS_ADDRESS" > %s; exec gnome-shell --headless --no-x11 '
               '--virtual-monitor %dx%d --wayland-display %s' % (addr_file, size[0], size[1], self.display))
        self.proc = subprocess.Popen(['dbus-run-session', '--', 'sh', '-c', cmd], env=env,
                                     stdout=self.log, stderr=subprocess.STDOUT, start_new_session=True)
        for _ in range(100):
            if os.path.exists(addr_file) and open(addr_file).read().strip():
                break
            time.sleep(0.1)
        addr = open(addr_file).read().strip()
        env.update({'DBUS_SESSION_BUS_ADDRESS': addr, 'WAYLAND_DISPLAY': self.display,
                    'BLIP_CONFIG_DIR': os.path.join(self.dir, 'blip'), 'PYTHONPATH': REPO,
                    'GDK_BACKEND': 'wayland', 'NO_AT_BRIDGE': '1', 'GTK_A11Y': 'none'})
        self.env = env
        self.bus = Gio.DBusConnection.new_for_address_sync(
            addr, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None, None)
        self.app = None
        self.children = []

    # --- D-Bus ---
    def call(self, dest, path, iface, method, sig=None, args=None, reply=None, timeout=5000):
        res = self.bus.call_sync(dest, path, iface, method, GLib.Variant(sig, args) if sig else None,
                                 GLib.VariantType.new(reply) if reply else None, Gio.DBusCallFlags.NONE,
                                 timeout, None)
        return res.unpack() if reply else None

    def has(self, name):
        return self.call('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                         'NameHasOwner', '(s)', (name,), '(b)')[0]

    def wait_name(self, name, timeout=40):
        end = time.time() + timeout
        while time.time() < end:
            try:
                if self.has(name):
                    return True
            except GLib.Error:
                pass
            time.sleep(0.2)
        raise RuntimeError('%s: %s never appeared (see %s)' % (self.name, name, self.dir))

    # --- the test driver inside the shell ---
    def js(self, code):
        return json.loads(self.call(*TEST, 'Eval', '(s)', (code,), '(s)')[0])

    def state(self):
        return self.js('return T.state();')

    def move(self, dx, dy):
        self.js('T.move(%r, %r);' % (dx, dy))

    def click(self, button=1):
        self.js('T.button(%d, true);' % button)
        time.sleep(0.05)
        self.js('T.button(%d, false);' % button)

    def type(self, text):
        for ch in text:
            self.js('T.key(%d, true);' % KEY[ch])
            time.sleep(0.03)
            self.js('T.key(%d, false);' % KEY[ch])
            time.sleep(0.03)

    def chord(self, *keys):
        for k in keys:
            self.js('T.key(%d, true);' % KEY[k])
            time.sleep(0.03)
        for k in reversed(keys):
            self.js('T.key(%d, false);' % KEY[k])
            time.sleep(0.03)

    def warp(self, x, y):
        self.js('T.warp(%d, %d);' % (x, y))

    def windows(self):
        return self.js('return T.windows();')

    def get_clip(self, mime):
        return bytes(self.call(*TEST, 'GetClip', '(s)', (mime,), '(ay)')[0])

    def shot(self, path):
        time.sleep(0.15)
        self.call(*TEST, 'Shot', '(s)', (path,), timeout=15000)

    # --- the Blip app ---
    def blip(self, *args):
        return subprocess.run([sys.executable, '-m', 'blip', *args], env=self.env,
                              capture_output=True, text=True, timeout=30)

    def start_app(self, *extra):
        self.app_log = open(os.path.join(self.dir, 'app.log'), 'a')
        self.app = subprocess.Popen([sys.executable, '-m', 'blip', '--background', '--no-audio', '--no-discovery',
                                     '--no-helper-install', '--port', str(self.port), '-v', *extra],
                                    env=self.env, stdout=self.app_log, stderr=subprocess.STDOUT)
        self.wait_name(APP, 20)

    def open_window(self):
        p = subprocess.Popen([sys.executable, '-m', 'blip'], env=self.env, stdout=self.app_log,
                             stderr=subprocess.STDOUT)
        p.wait(20)

    def close_window(self):
        self.js('const w = global.display.get_focus_window(); if (w) w.delete(global.get_current_time());')

    def status(self):
        return json.loads(self.call(*SVC, 'GetStatus', reply='(s)')[0])

    def svc(self, method, sig=None, args=None, reply=None):
        return self.call(*SVC, method, sig, args, reply)

    def spawn(self, *cmd, log='child.log'):
        p = subprocess.Popen(list(cmd), env=self.env, stdout=open(os.path.join(self.dir, log), 'w'),
                             stderr=subprocess.STDOUT)
        self.children.append(p)
        return p

    def stop(self):
        for p in [self.app, *self.children]:
            if p and p.poll() is None:
                p.terminate()
        time.sleep(0.5)
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            time.sleep(0.5)
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGKILL)


def until(pred, timeout=10, what='condition'):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            last = pred()
            if last:
                return last
        except Exception as e:      # noqa: BLE001 - keep polling, report the last error
            last = e
        time.sleep(0.1)
    raise AssertionError('timed out waiting for %s (last: %r)' % (what, last))


def near(p, q, tol=2):
    return abs(p[0] - q[0]) <= tol and abs(p[1] - q[1]) <= tol


def main(out):
    os.makedirs(out, exist_ok=True)
    root = tempfile.mkdtemp(prefix='blip-headless-')
    # Both use Large Text (text x1.25); the laptop also has a large cursor.
    large = "[org/gnome/desktop/interface]\ntext-scaling-factor=1.25\n"
    a = Session('Desktop', (1920, 1080), root, free_port(), large)
    b = Session('Laptop', (1366, 768), root, free_port(), large + 'cursor-size=48\n')
    results = []

    def ok(msg):
        results.append(msg)
        print('  ✓', msg, flush=True)

    try:
        for s in (a, b):
            s.wait_name(SHELL[0])
            s.wait_name(TEST[0])
            s.js('Main.overview.hide(); return true;')
            assert s.call(*SHELL, 'GetVersion', reply='(u)')[0] == 2
        ok('Blip helper loaded in both shells')
        assert a.state()['indicator'] is False
        ok('top-bar icon stays hidden while the app is not running')

        # ---- the app, and pairing through it ----
        a.start_app()
        b.start_app('--peer', '127.0.0.1:%d' % a.port)
        until(lambda: a.state()['indicator'], 5, 'top-bar icon')
        ok('app running in the background on both; top-bar icon shown')
        a.open_window()
        until(lambda: any(w['title'] == 'Blip' for w in a.windows()), 10, 'Blip window')
        time.sleep(1.0)
        a.warp(1500, 900)
        a.shot(os.path.join(out, '0-desktop-pairing-window.png'))
        a.close_window()
        ok('opening Blip a second time shows the window (pairing page)')

        r = a.blip('init', '--name', 'Desktop', '--color', 'blue')
        assert r.returncode == 0, r.stdout + r.stderr
        code = re.search(r'Pairing code:\s+(\S+)', r.stdout).group(1)
        r = b.blip('pair', code, '--name', 'Laptop', '--color', 'orange')
        assert r.returncode == 0, r.stdout + r.stderr
        until(lambda: a.status()['connected'] and b.status()['connected'], 20, 'apps to connect')
        ok('paired through the running apps and connected')
        until(lambda: a.status()['peer'].get('screen') and b.status()['peer'].get('screen'), 5, 'screen sizes')
        a.svc('SetLayout', '(si)', ('right', 0))
        until(lambda: b.status()['layout'] == {'side': 'left', 'offset': 0}, 5, 'layout sync')
        ok('laptop placed to the right of the desktop; the laptop sees the desktop on its left')

        # ---- before crossing: each screen has only its own, normal cursor ----
        a.warp(900, 500)
        b.warp(683, 384)
        target = b.spawn(sys.executable, TARGET, os.path.join(b.dir, 'target.json'), log='target.log')
        tfile = os.path.join(b.dir, 'target.json')
        until(lambda: json.load(open(tfile))['ready'], 15, 'target window')
        def target_win():
            w = next((w for w in b.windows() if w['title'] == 'Blip test target'), None)
            return w if w and w['w'] > 0 and w['focus'] else None
        tw = until(target_win, 10, 'target window laid out and focused')
        b.warp(683, 384)
        for s in (a, b):
            st = s.state()
            assert not st['visitor']['visible'] and not st['hidden'] and not st['capture'], st
        a.shot(os.path.join(out, '1-desktop-before.png'))
        b.shot(os.path.join(out, '1-laptop-before.png'))
        ok('before crossing: no extra cursor on either screen, normal cursors visible')

        # ---- the desktop's cursor crosses to the laptop ----
        a.warp(1919, 300)
        until(lambda: a.state()['capture'] and a.status()['away'], 5, 'desktop capture')
        st = until(lambda: b.state()['visitor']['active'] and b.state(), 5, 'visitor on laptop')
        v = st['visitor']
        assert near((v['x'], v['y']), (2, 300)), v
        assert v['name'] == 'Desktop' and v['color'].lower() == '#2f7de1', v
        assert st['visitor']['size'] == 68 and st['visitor']['ghostSize'] == 68, st     # cursor-size 48
        assert a.state()['visitor']['size'] == 34                                       # cursor-size 24
        assert 'capture' in a.state()['hidden']
        assert not st['hidden'] and near(st['pointer'], (683, 384)), st
        ok('crossing at desktop (1919, 300): desktop cursor hidden and captured; '
           'blue "Desktop" cursor appears on the laptop at (2, 300)')
        ok("the visitor and waiting arrows follow each screen's cursor size (48 on the laptop, 24 on the desktop)")
        ok("the laptop's own cursor is untouched and still visible at (683, 384)")

        # ---- the desktop mouse moves the visitor; the laptop's cursor waits ----
        a.move(150, 100)
        st = until(lambda: b.state()['visitor']['x'] > 100 and b.state(), 5, 'visitor to move')
        v = st['visitor']
        assert near((v['x'], v['y']), (152, 400), 3), v
        assert v['owner'] == 'visitor' and v['ghost'] and 'visitor' in st['hidden'], st
        assert near(st['pointer'], (v['x'], v['y']), 1), st
        assert near(v['local'], (683, 384)), v
        ok('desktop mouse moved (+150, +100): visitor now at (%d, %d), laptop cursor waits at (683, 384)'
           % (v['x'], v['y']))
        a.move(200, 30)
        time.sleep(0.9)
        b.shot(os.path.join(out, '2-laptop-two-cursors.png'))
        a.shot(os.path.join(out, '2-desktop-cursor-away.png'))
        v = b.state()['visitor']

        # ---- clicks and typing from the desktop land in the laptop's window ----
        a.click(1)
        t = until(lambda: json.load(open(tfile))['clicks'] and json.load(open(tfile)), 5, 'click on target')
        btn, cx, cy = t['clicks'][-1]
        sx, sy = tw['x'] + cx, tw['y'] + cy
        assert btn == 1 and near((sx, sy), (v['x'], v['y']), 3), (t, tw, v)
        ok('desktop click lands in the laptop window at the visitor position (%d, %d)' % (sx, sy))
        a.type('hi')
        until(lambda: json.load(open(tfile))['text'] == 'hi', 5, 'typed text')
        ok('desktop keyboard types "hi" into the focused laptop window')
        a.click(3)
        until(lambda: json.load(open(tfile))['clicks'][-1][0] == 3, 5, 'right click')
        until(lambda: not b.state()['visitor']['buttons'], 5, 'right button released')
        time.sleep(0.5)
        b.shot(os.path.join(out, '2-laptop-context-menu.png'))
        a.type(['esc'])      # close the context menu the right-click opened
        ok('right-click works too (it opens the window\'s context menu; Esc from the desktop closes it)')

        # ---- the laptop's own mouse takes its cursor back ----
        b.move(20, 10)
        st = until(lambda: b.state()['visitor']['owner'] == 'local' and b.state(), 5, 'laptop to take pointer back')
        assert near(st['pointer'], (703, 394), 2), st
        assert not st['hidden'] and not st['visitor']['ghost'] and st['visitor']['visible'], st
        ok("laptop mouse moved: its own cursor continues from (683, 384) to %s; visitor stays put"
           % (tuple(st['pointer']),))

        # ---- your own drag is safe: the visitor still moves, but its clicks wait ----
        clicks = lambda: json.load(open(tfile))['clicks']       # noqa: E731
        n = len(clicks())
        b.js('T.button(1, true);')                  # the laptop starts a drag with its own mouse
        until(lambda: len(clicks()) == n + 1, 5, 'laptop press')
        x0 = b.state()['visitor']['x']
        a.move(10, 0)
        until(lambda: b.state()['visitor']['x'] == x0 + 10, 5, 'visitor moves during the drag')
        a.click(1)
        time.sleep(0.8)
        st = b.state()
        assert len(clicks()) == n + 1, clicks()
        assert near(st['pointer'], (703, 394), 1) and st['visitor']['owner'] == 'local', st
        b.js('T.button(1, false);')                 # the laptop lets go
        until(lambda: len(clicks()) == n + 2, 5, 'held click to land')
        btn, cx, cy = clicks()[-1]
        v = b.state()['visitor']
        assert near((tw['x'] + cx, tw['y'] + cy), (v['x'], v['y']), 3), (clicks(), v)
        until(lambda: not b.state()['visitor']['buttons'], 5, 'visitor release')
        ok("while the laptop's own mouse drags, the visitor moves but its click waits; "
           'it lands at the visitor once the drag ends')

        # ---- an idle visitor fades, and comes back when moved ----
        until(lambda: b.state()['visitor']['opacity'] == 0, 6, 'visitor to fade')
        ok('idle visitor faded out after ~3 s')
        x0 = b.state()['visitor']['x']
        a.move(5, 0)
        st = until(lambda: b.state()['visitor']['opacity'] == 255 and b.state(), 5, 'visitor back')
        assert near((st['visitor']['x'], 0), (x0 + 5, 0), 2), st
        ok('it reappears in the same spot when the desktop mouse moves again')

        # ---- shared clipboard, both ways, text and image ----
        a.js('T.setClip("text/plain;charset=utf-8", "hello from the desktop");')
        until(lambda: b.get_clip('text/plain;charset=utf-8') == b'hello from the desktop', 8, 'clipboard to laptop')
        ok('clipboard text copied on the desktop is on the laptop')
        b.js('T.setClip("text/plain;charset=utf-8", "and back from the laptop");')
        until(lambda: a.get_clip('text/plain;charset=utf-8') == b'and back from the laptop', 8, 'clipboard back')
        ok('clipboard text copied on the laptop is on the desktop')
        png = open(os.path.join(REPO, 'data', 'icons', '%s.svg' % APP), 'rb').read()   # any bytes will do
        a.js('const src = Meta.SelectionSourceMemory.new("image/png", new GLib.Bytes(new Uint8Array(%s)));'
             'global.display.get_selection().set_owner(Meta.SelectionType.SELECTION_CLIPBOARD, src);'
             % json.dumps(list(png)))
        until(lambda: b.get_clip('image/png') == png, 8, 'image clipboard')
        ok('copied images go across too (%d bytes)' % len(png))

        # ---- the visitor goes home through the laptop's left edge ----
        x = b.state()['visitor']['x']
        a.move(-(x + 20), 0)
        until(lambda: not a.state()['capture'] and not a.status()['away'], 5, 'desktop cursor home')
        st = a.state()
        assert st['pointer'][0] == 1917 and not st['hidden'], st
        until(lambda: not b.state()['visitor']['active'] and not b.state()['visitor']['visible'], 5, 'visitor gone')
        ok('visitor pushed through the laptop\'s left edge: desktop cursor back at %s, visible'
           % (tuple(st['pointer']),))

        # ---- both cursors swapped at once ----
        a.warp(1919, 200)
        until(lambda: b.state()['visitor']['active'], 5, 'desktop cursor on laptop')
        a.move(300, 200)
        until(lambda: b.state()['visitor']['x'] > 250, 5, 'visitor moves')
        b.move(-5, 0)        # the laptop's own mouse takes its cursor back first...
        until(lambda: b.state()['visitor']['owner'] == 'local', 5, 'laptop cursor back')
        b.warp(0, 300)       # ...then pushes it through its left edge
        until(lambda: b.state()['capture'] and a.state()['visitor']['active'], 5, 'laptop cursor on desktop')
        av = a.state()['visitor']
        assert av['name'] == 'Laptop' and av['color'].lower() == '#e0613a' and near((av['x'], av['y']), (1917, 300)), av
        ok('both cursors away at once: orange "Laptop" cursor on the desktop, blue "Desktop" one on the laptop')
        n = len(json.load(open(tfile))['clicks'])
        a.click(1)
        until(lambda: len(json.load(open(tfile))['clicks']) > n, 5, 'click while swapped')
        a.type('ok')
        until(lambda: json.load(open(tfile))['text'] == 'hiok', 5, 'typing while swapped')
        ok('while swapped, the desktop still clicks and types in the laptop window ("hiok")')
        b.shot(os.path.join(out, '3-laptop-swapped.png'))
        a.shot(os.path.join(out, '3-desktop-swapped.png'))

        b.svc('Home')
        st = until(lambda: not b.state()['capture'] and b.state(), 5, 'laptop cursor home')
        until(lambda: not a.state()['visitor']['active'], 5, 'laptop visitor gone from desktop')
        st = b.state()
        assert near(st['pointer'], (683, 384), 1) and st['visitor']['owner'] == 'local' and not st['hidden'], st
        assert st['visitor']['active'], st
        ok('laptop cursor called home (683, 384) while the desktop cursor stays on the laptop')
        a.chord('ctrl', 'alt', 'shift', 'esc')
        until(lambda: not a.state()['capture'], 5, 'desktop cursor home by hotkey')
        st = a.state()
        assert near(st['pointer'], (960, 540), 1) and not st['hidden'], st
        until(lambda: not b.state()['visitor']['active'], 5, 'visitor gone')
        ok('Ctrl+Alt+Shift+Esc brings the desktop cursor home to the middle of its screen')

        # ---- Zoom (the magnifier) doesn't chase or show the hidden cursor ----
        a.js('Main.magnifier.setActive(true);')
        until(lambda: a.state()['magnifier']['tracking'], 5, 'magnifier on')
        a.warp(1919, 500)
        st = until(lambda: a.state()['capture'] and a.state(), 5, 'cross with zoom on')
        assert st['magnifier'] == {'active': True, 'tracking': False, 'sprite': 0}, st
        a.svc('Home')
        st = until(lambda: not a.state()['capture'] and a.state(), 5, 'home with zoom on')
        assert st['magnifier'] == {'active': True, 'tracking': True, 'sprite': 255}, st
        a.js('Main.magnifier.setActive(false);')
        until(lambda: not b.state()['visitor']['active'], 5, 'visitor gone')
        ok('with Zoom on, the zoomed view stays put and shows no stray cursor while the cursor is away')

        # ---- Arrange screens with large text and long names ----
        st = a.status()
        st['me']['name'] = 'Living-Room-Desktop-PC'
        st['peer']['name'] = "Sam's ThinkPad X1 Carbon Gen 12"
        arr = a.spawn(sys.executable, os.path.join(HERE, 'show_arrange.py'), json.dumps(st), log='arrange.log')
        until(lambda: any(w['title'] == 'Arrange test' for w in a.windows()), 10, 'arrange window')
        time.sleep(1.5)
        a.warp(1800, 1000)
        a.shot(os.path.join(out, '5-desktop-arrange-large-text.png'))
        arr.terminate()
        ok('Arrange screens opens with large text (screenshot)')

        # ---- the app window, connected ----
        a.warp(1500, 900)
        a.open_window()
        until(lambda: any(w['title'] == 'Blip' for w in a.windows()), 10, 'Blip window')
        time.sleep(1.0)
        a.shot(os.path.join(out, '4-desktop-window.png'))
        a.close_window()
        ok('Blip window shows the connected state')

        # ---- if the app dies while the cursor is away, nothing stays hidden ----
        a.warp(1919, 500)
        until(lambda: a.state()['capture'] and b.state()['visitor']['active'], 5, 'cross before kill')
        a.app.send_signal(signal.SIGKILL)
        a.app.wait(5)
        st = until(lambda: not a.state()['capture'] and not a.state()['hidden'] and a.state(), 5, 'desktop restored')
        assert not st['indicator'], st
        ok('killing the desktop app mid-visit gives the desktop its cursor back and hides the top-bar icon')
        until(lambda: not b.state()['visitor']['active'], 20, 'laptop visitor to leave')
        until(lambda: not b.status()['connected'], 20, 'laptop to notice')
        ok('the laptop removes the visitor and notices the desktop went away')
        target.terminate()
    except Exception:
        for s in (a, b):
            try:
                print('%s state: %s' % (s.name, s.state()))
            except Exception as e:      # noqa: BLE001
                print('%s state unavailable: %s' % (s.name, e))
        raise
    finally:
        a.stop()
        b.stop()
        print('logs:', root)
    print('%d checks passed' % len(results))


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else '/tmp/blip-shots')
