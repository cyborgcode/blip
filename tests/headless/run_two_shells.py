#!/usr/bin/env python3
"""End-to-end check with two private, headless GNOME Shells on this machine.

Each shell gets its own D-Bus session, settings and Wayland socket, so nothing touches
the desktop you are logged into. The real extension and the real daemon run in both
(input devices and audio are stubbed out). Screenshots go to OUTDIR.

    python3 tests/headless/run_two_shells.py /tmp/linkdesk-shots
"""

import json
import os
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
EXT = os.path.join(REPO, 'extension', 'linkdesk@linkdesk.local')
HELPER = os.path.join(HERE, 'ldtest@local')


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Session:
    def __init__(self, name, size, root, port):
        self.name, self.size, self.port = name, size, port
        self.dir = os.path.join(root, name)
        ext_dir = os.path.join(self.dir, 'data', 'gnome-shell', 'extensions')
        os.makedirs(ext_dir)
        shutil.copytree(EXT, os.path.join(ext_dir, 'linkdesk@linkdesk.local'))
        shutil.copytree(HELPER, os.path.join(ext_dir, 'ldtest@local'))
        kf = os.path.join(self.dir, 'config', 'glib-2.0', 'settings')
        os.makedirs(kf)
        with open(os.path.join(kf, 'keyfile'), 'w') as f:
            f.write("[org/gnome/shell]\n"
                    "enabled-extensions=['linkdesk@linkdesk.local', 'ldtest@local']\n"
                    "disable-user-extensions=false\n"
                    "welcome-dialog-last-shown-version='999'\n")
        self.display = 'ld-%s-0' % name.lower()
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
                    'LINKDESK_CONFIG_DIR': os.path.join(self.dir, 'linkdesk'), 'PYTHONPATH': REPO,
                    'GDK_BACKEND': 'wayland'})
        self.env = env
        self.bus = Gio.DBusConnection.new_for_address_sync(
            addr, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None, None)
        self.daemon = None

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
        raise RuntimeError('%s: %s never appeared (see %s/shell.log)' % (self.name, name, self.dir))

    def eval(self, code):
        return json.loads(self.call('io.ldtest', '/io/ldtest', 'io.ldtest', 'Eval', '(s)', (code,), '(s)')[0])

    def shot(self, path):
        self.call('io.ldtest', '/io/ldtest', 'io.ldtest', 'Shot', '(s)', (path,), timeout=15000)

    def ld(self, *args):
        return subprocess.run([sys.executable, '-m', 'linkdesk', *args], env=self.env,
                              capture_output=True, text=True, timeout=30)

    def start_daemon(self, *extra):
        self.dlog = open(os.path.join(self.dir, 'daemon.log'), 'w')
        self.daemon = subprocess.Popen([sys.executable, '-m', 'linkdesk', 'run', '--no-input', '--no-audio',
                                        '--no-discovery', '--port', str(self.port), '-v', *extra],
                                       env=self.env, stdout=self.dlog, stderr=subprocess.STDOUT)

    def status(self):
        return json.loads(self.call('io.github.linkdesk.Daemon', '/io/github/linkdesk/Daemon',
                                    'io.github.linkdesk.Daemon', 'GetStatus', reply='(s)')[0])

    def shell(self, method, sig=None, args=None, reply=None):
        return self.call('io.github.linkdesk.Shell', '/io/github/linkdesk/Shell', 'io.github.linkdesk.Shell',
                         method, sig, args, reply)

    def pointer(self):
        return self.shell('GetPointer', reply='(iiu)')[:2]

    def stop(self):
        for p in (self.daemon, self.proc):
            if p and p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM) if p is self.proc else p.terminate()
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
        except Exception as e:
            last = e
        time.sleep(0.1)
    raise AssertionError('timed out waiting for %s (last: %r)' % (what, last))


def main(out):
    os.makedirs(out, exist_ok=True)
    root = tempfile.mkdtemp(prefix='linkdesk-headless-')
    a = Session('Desktop', (1920, 1080), root, free_port())
    b = Session('Laptop', (1366, 768), root, free_port())
    results = []

    def ok(msg):
        results.append(msg)
        print('  ✓', msg)

    try:
        for s in (a, b):
            s.wait_name('io.github.linkdesk.Shell')
            s.wait_name('io.ldtest')
            s.eval('Main.overview.hide(); return true;')
        ok('extension loaded in both shells')
        lay = json.loads(a.shell('GetLayout', reply='(s)')[0])
        assert lay['monitors'][0]['width'] == 1920, lay
        ok('GetLayout reports %dx%d' % (lay['monitors'][0]['width'], lay['monitors'][0]['height']))

        r = a.ld('init', '--name', 'Desktop', '--color', 'blue')
        code = json.load(open(os.path.join(a.dir, 'linkdesk', 'config.json')))['code']
        r = b.ld('pair', code, '--name', 'Laptop', '--color', 'orange')
        assert r.returncode == 0, r.stdout + r.stderr
        a.start_daemon()
        b.start_daemon('--peer', '127.0.0.1:%d' % a.port)
        until(lambda: a.status()['connected'] and b.status()['connected'], 20, 'daemons to connect')
        ok('daemons paired and connected')
        until(lambda: a.status()['peer']['screen'], 5, 'peer screen size')

        # Before the first crossing both screens show their own labeled cursor.
        a.shell('WarpPointer', '(ii)', (900, 500))
        b.shell('WarpPointer', '(ii)', (500, 350))
        time.sleep(0.6)
        a.shot(os.path.join(out, '1-desktop-own-cursor.png'))
        b.shot(os.path.join(out, '1-laptop-own-cursor.png'))
        vis = a.eval("const w = Main.layoutManager.uiGroup.get_children().find(c => c.get_children().some(k => k.style_class === 'linkdesk-pill')); return w ? [w.visible, w.get_children()[1].text] : null;")
        assert vis == [True, 'Desktop'], vis
        ok('labeled cursor visible on the desktop: %s' % vis[1])

        # Push the desktop cursor over its right edge.
        a.shell('WarpPointer', '(ii)', (1919, 300))
        until(lambda: a.status()['focus'] == 'there', 5, 'desktop to hand over focus')
        until(lambda: tuple(b.pointer()) == (2, 300), 5, 'laptop pointer at entry point')
        ok('crossing at desktop (1919, 300) → laptop pointer at %s' % (tuple(b.pointer()),))
        hidden = a.eval("const w = Main.layoutManager.uiGroup.get_children().find(c => c.get_children().some(k => k.style_class === 'linkdesk-pill')); return w.visible;")
        assert hidden is False
        ok('desktop cursor hidden while it is on the laptop')
        b.shell('WarpPointer', '(ii)', (560, 330))     # simulate the forwarded mouse moving on
        time.sleep(0.6)
        b.shot(os.path.join(out, '2-laptop-driven-by-desktop.png'))
        a.shot(os.path.join(out, '2-desktop-while-away.png'))
        label = b.eval("const w = Main.layoutManager.uiGroup.get_children().find(c => c.get_children().some(k => k.style_class === 'linkdesk-pill')); return w.get_children()[1].text;")
        assert label == 'Desktop', label
        ok('laptop shows the "Desktop" cursor while the desktop mouse drives it')

        # And back across the laptop's left edge.
        b.shell('WarpPointer', '(ii)', (0, 200))
        until(lambda: b.status()['focus'] == 'there' and a.status()['focus'] == 'here', 5, 'focus back')
        until(lambda: tuple(a.pointer()) == (1917, 200), 5, 'desktop pointer at entry point')
        ok('crossing back at laptop (0, 200) → desktop pointer at %s' % (tuple(a.pointer()),))

        # Rearrange: laptop below the desktop, centered.
        a.call('io.github.linkdesk.Daemon', '/io/github/linkdesk/Daemon', 'io.github.linkdesk.Daemon',
               'SetLayout', '(si)', ('bottom', 277))
        until(lambda: b.status()['layout'] == {'side': 'top', 'offset': -277}, 5, 'layout sync')
        ok('arrangement synced to the laptop as {side: top, offset: -277}')
        a.shell('WarpPointer', '(ii)', (1000, 1079))
        until(lambda: tuple(b.pointer()) == (723, 2), 5, 'entry from bottom edge')
        ok('crossing at desktop bottom (1000, 1079) → laptop pointer at (723, 2)')
        b.shell('WarpPointer', '(ii)', (723, 0))
        until(lambda: a.status()['focus'] == 'here', 5, 'focus back to desktop')

        # The arrange window.
        a.call('io.github.linkdesk.Daemon', '/io/github/linkdesk/Daemon', 'io.github.linkdesk.Daemon',
               'SetLayout', '(si)', ('right', 156))
        arr = subprocess.Popen([sys.executable, '-m', 'linkdesk', 'arrange'], env=a.env,
                               stdout=open(os.path.join(a.dir, 'arrange.log'), 'w'), stderr=subprocess.STDOUT)
        time.sleep(3)
        a.shell('WarpPointer', '(ii)', (1500, 900))
        time.sleep(0.4)
        a.shot(os.path.join(out, '3-arrange-window.png'))
        arr.terminate()
        ok('arrange window opened')

        # Stopping the daemon must bring the normal cursor back.
        a.shell('WarpPointer', '(ii)', (1919, 500))
        until(lambda: a.status()['focus'] == 'there', 5, 'handover before stop')
        a.daemon.terminate()
        a.daemon.wait(10)
        until(lambda: a.eval("const w = Main.layoutManager.uiGroup.get_children().find(c => c.get_children().some(k => k.style_class === 'linkdesk-pill')); return !w.visible && global.backend.get_cursor_tracker().get_pointer_visible();"), 5, 'cursor restored')
        ok('stopping the daemon restores the normal cursor')
        until(lambda: not b.status()['connected'], 15, 'laptop to notice')
        ok('laptop noticed the desktop went away')
    finally:
        a.stop()
        b.stop()
        print('logs:', root)
    print('%d checks passed' % len(results))


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else '/tmp/linkdesk-shots')
