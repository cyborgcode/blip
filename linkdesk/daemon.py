"""The LinkDesk daemon. The same program runs on both machines.

State model (like one desktop stretched over two screens):
  * focus_owner is the machine whose screen has the cursor, or None before the
    cursor has crossed for the first time (each machine then works on its own).
  * The focused machine uses its devices normally and replays the other machine's
    devices through virtual copies. The unfocused machine grabs its devices and
    forwards them, and hides its pointer.
  * The focused machine's GNOME Shell extension watches the edge that touches the
    other screen. Hitting it hands focus over, with the matching entry point.
"""

import concurrent.futures
import json
import logging
import os
import shutil
import signal
import sys
import threading
import time

from gi.repository import Gio, GLib

from . import audio, config as C, layout as L, net

log = logging.getLogger('linkdesk')

PROTO = 1
DAEMON_BUS = 'io.github.linkdesk.Daemon'
DAEMON_PATH = '/io/github/linkdesk/Daemon'
DAEMON_XML = '''<node>
  <interface name="io.github.linkdesk.Daemon">
    <method name="GetStatus"><arg type="s" name="json" direction="out"/></method>
    <method name="SetLayout">
      <arg type="s" name="side" direction="in"/>
      <arg type="i" name="offset" direction="in"/>
    </method>
    <method name="SetHeadphones"><arg type="s" name="where" direction="in"/></method>
    <method name="PullHere"/>
    <signal name="StatusChanged"><arg type="s" name="json"/></signal>
  </interface>
</node>'''


def idle(fn, *args):
    def run():
        try:
            fn(*args)
        except Exception:
            log.exception('error in %s', getattr(fn, '__name__', fn))
        return False
    GLib.idle_add(run)


def launcher_argv(*args):
    exe = shutil.which('linkdesk') or os.path.expanduser('~/.local/bin/linkdesk')
    if os.path.exists(exe):
        return [exe, *args]
    return [sys.executable, '-m', 'linkdesk', *args]


class Daemon:
    def __init__(self, cfg, shell=None, inputs=None, mirror_factory=None,
                 enable_audio=True, enable_discovery=True, export_dbus=True):
        self.cfg = cfg
        self.me = cfg['node_id']
        self.psk = C.psk_from_code(cfg['code'])
        self.group = C.group_id(cfg['code'])
        self.loop = GLib.MainLoop()

        self.conn = None              # control connection (net.Connection)
        self.peer = None              # the peer's hello
        self.peer_host = None
        self.mirrors = {}             # peer device id -> Mirror
        self.focus_seq = 0
        self.focus_owner = None
        self.driver = 'local'         # whose devices moved this screen's pointer last
        self.monitors = None
        self._last_cursor = None
        self._candidates = {}         # node id -> (ip, port, last_seen)
        self._dialing = False
        self._last_dial = 0.0
        self._mirror_error = None

        self.enable_audio = enable_audio and audio.available()
        self.enable_discovery = enable_discovery
        self.export_dbus = export_dbus
        self.audio_conn = None
        self._audio_jobs = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self.streamer = audio.Streamer(self._audio_connect) if self.enable_audio else None
        self.receiver = audio.Receiver() if self.enable_audio else None

        if shell is None:
            from .shell import ShellClient
            shell = ShellClient(self._on_zone_hit, self._on_shell_layout, self._on_shell_available,
                                self._on_menu_action)
        self.shell = shell
        if inputs is None:
            from .inputs import InputManager
            inputs = InputManager(self._on_local_frame, self._on_local_activity,
                                  self._on_local_devices, self._on_hotkey)
        self.inputs = inputs
        if mirror_factory is None:
            from .inputs import Mirror
            mirror_factory = Mirror
        self.mirror_factory = mirror_factory
        self.server = None
        self.discovery = None
        self._bus = None

    # ------------------------------------------------------------------ helpers
    @property
    def name(self):
        return self.cfg['name']

    def linked(self):
        return self.conn is not None and not self.conn.closed and self.peer is not None

    def peer_id(self):
        return self.peer['node_id'] if self.peer else None

    def shared(self):
        return self.cfg['shared']

    def my_screen(self):
        if not self.monitors:
            return None
        b = L.bounds(self.monitors)
        return {'w': b[2] - b[0], 'h': b[3] - b[1]}

    def peer_screen(self):
        s = (self.peer or {}).get('screen') or self.cfg['peer_cache'].get('screen')
        return (s['w'], s['h']) if s else None

    def hello(self, channel='control'):
        return {'t': 'hello', 'v': PROTO, 'channel': channel, 'node_id': self.me, 'name': self.name,
                'color': self.cfg['color'], 'port': self.cfg['port'], 'screen': self.my_screen(),
                'shared': self.shared(), 'focus_seq': self.focus_seq}

    # ------------------------------------------------------------------ lifecycle
    def run(self):
        self.start()
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self._quit)
        self.loop.run()
        self._shutdown()

    def start(self):
        if self.enable_audio:
            try:
                audio.cleanup_leftovers()
            except Exception as e:
                log.warning('audio cleanup failed: %s', e)
        if self.export_dbus:
            self._export_dbus()
        self.server = net.Server(self.cfg['port'], self.psk, lambda ch: self.hello(ch), self._on_accept_thread)
        self.server.start()
        if self.enable_discovery:
            self.discovery = net.Discovery(C.DISCOVERY_PORT, self.group, self.me, self.name,
                                           self.cfg['port'], self._on_discovered_thread)
            self.discovery.start()
        self.inputs.start()
        GLib.timeout_add(1000, self._tick)
        log.info('%s is ready (listening on port %d)', self.name, self.cfg['port'])
        if getattr(self.shell, 'available', False):
            self._reload_monitors()
        self._refresh()

    def _quit(self, *_):
        self.loop.quit()
        return False

    def _shutdown(self):
        log.info('shutting down')
        self.inputs.stop()
        if self.conn:
            c, self.conn = self.conn, None
            c.close('shutting down')
        self._teardown_peer_state()
        if hasattr(self.shell, 'reset_sync'):
            self.shell.reset_sync()
        if self.server:
            self.server.stop()
        if self.discovery:
            self.discovery.stop()
        if self.streamer:
            self.streamer.set_active(False)
        if self.receiver:
            self.receiver.stop()
        time.sleep(0.3)

    # ------------------------------------------------------------------ D-Bus
    def _export_dbus(self):
        self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        node = Gio.DBusNodeInfo.new_for_xml(DAEMON_XML)
        self._bus.register_object(DAEMON_PATH, node.interfaces[0], self._dbus_call, None, None)

        def lost(*_):
            log.error('another LinkDesk daemon is already running in this session')
            self.loop.quit()
        Gio.bus_own_name_on_connection(self._bus, DAEMON_BUS, Gio.BusNameOwnerFlags.NONE, None, lost)

    def _dbus_call(self, conn, sender, path, iface, method, params, invocation):
        try:
            if method == 'GetStatus':
                invocation.return_value(GLib.Variant('(s)', (json.dumps(self.status()),)))
            elif method == 'SetLayout':
                side, offset = params.unpack()
                if side not in L.SIDES:
                    raise ValueError('side must be one of %s' % ', '.join(L.SIDES))
                self.set_layout({'side': side, 'offset': int(offset)})
                invocation.return_value(None)
            elif method == 'SetHeadphones':
                self.set_headphones(params.unpack()[0])
                invocation.return_value(None)
            elif method == 'PullHere':
                self._pull_here()
                invocation.return_value(None)
        except Exception as e:
            invocation.return_dbus_error('io.github.linkdesk.Error', str(e))

    def status(self):
        cache = self.cfg['peer_cache']
        peer = None
        if self.peer or cache.get('name'):
            peer = {'id': self.peer_id(), 'name': (self.peer or {}).get('name') or cache.get('name'),
                    'color': (self.peer or {}).get('color') or cache.get('color'),
                    'screen': (self.peer or {}).get('screen') or cache.get('screen'),
                    'host': self.peer_host}
        hp = self.shared().get('headphones')
        focus = None
        if self.focus_owner == self.me:
            focus = 'here'
        elif self.focus_owner is not None:
            focus = 'there'
        return {'connected': self.linked(), 'me': {'id': self.me, 'name': self.name, 'color': self.cfg['color'],
                                                    'screen': self.my_screen()},
                'peer': peer, 'layout': self.shared()['layout'], 'focus': focus,
                'headphones': 'here' if hp == self.me else ('there' if hp else None),
                'problem': self._mirror_error, 'arrange_cmd': launcher_argv('arrange')}

    def _publish_status(self):
        st = self.status()
        self.shell.set_status(st)
        if self._bus:
            self._bus.emit_signal(None, DAEMON_PATH, DAEMON_BUS, 'StatusChanged',
                                  GLib.Variant('(s)', (json.dumps(st),)))

    # ------------------------------------------------------------------ shared settings
    def set_layout(self, lay):
        self.shared()['layout'] = {'side': lay['side'], 'offset': int(lay['offset'])}
        C.touch_shared(self.cfg)
        C.save(self.cfg)
        self._send_shared()
        self._refresh()

    def set_headphones(self, where):
        if where == 'here':
            self.shared()['headphones'] = self.me
        elif where == 'there':
            if not self.peer_id():
                raise ValueError('the other machine is not connected yet')
            self.shared()['headphones'] = self.peer_id()
        elif where in ('off', 'none', ''):
            self.shared()['headphones'] = None
        else:
            raise ValueError("use 'here', 'there' or 'off'")
        C.touch_shared(self.cfg)
        C.save(self.cfg)
        self._send_shared()
        self._refresh()

    def _send_shared(self):
        if self.linked():
            self.conn.send_json({'t': 'shared', 'shared': self.shared()})

    def _adopt_shared(self, theirs):
        """Take the peer's copy of the shared settings if it is newer. On a tie the lower
        node id wins, so both sides always end up with mirror-image layouts."""
        if not theirs:
            return
        t_ts, m_ts = float(theirs.get('ts', 0)), float(self.shared().get('ts', 0))
        if t_ts < m_ts or (t_ts == m_ts and not (self.peer_id() and self.peer_id() < self.me)):
            return
        self.cfg['shared'] = {'layout': L.mirror(theirs['layout']), 'headphones': theirs.get('headphones'),
                              'ts': float(theirs['ts'])}
        C.save(self.cfg)
        log.info('took screen arrangement from %s: they are on my %s', self.peer and self.peer.get('name'),
                 self.shared()['layout']['side'])

    # ------------------------------------------------------------------ connections
    def _on_discovered_thread(self, ip, port, node, name):
        idle(self._discovered, ip, port, node, name)

    def _discovered(self, ip, port, node, name):
        first = node not in self._candidates
        seen = self._candidates.get(node, (None, None, time.monotonic(), time.monotonic()))
        self._candidates[node] = (ip, port, seen[2], time.monotonic())
        if first and not self.linked():
            log.info('found %s at %s', name, ip)

    def _tick(self):
        now = time.monotonic()
        if self.linked() or self._dialing or now - self._last_dial < 2.5:
            return True
        targets = []
        host = self.cfg.get('peer_host')
        if host:
            h, _, p = host.partition(':')
            targets.append((h, int(p or C.DEFAULT_PORT)))
        for node, (ip, port, first_seen, last_seen) in list(self._candidates.items()):
            if now - last_seen > 10:
                continue
            # The lower id dials; the other waits, but dials anyway if nothing happens.
            if self.me < node or now - first_seen > 8:
                targets.append((ip, port))
        if not targets:
            return True
        self._dialing = True
        self._last_dial = now
        my_hello = self.hello()

        def dial():
            try:
                for h, p in targets:
                    try:
                        ch, hello = net.connect(h, p, self.psk, my_hello)
                    except Exception as e:
                        log.debug('could not connect to %s:%s: %s', h, p, e)
                        continue
                    idle(self._adopt, ch, hello, h, True)
                    return
            finally:
                idle(self._dial_done)
        threading.Thread(target=dial, daemon=True).start()
        return True

    def _dial_done(self):
        self._dialing = False

    def _on_accept_thread(self, channel, hello, addr):
        if hello.get('channel') == 'audio':
            idle(self._accept_audio, channel, hello, addr[0])
        else:
            idle(self._adopt, channel, hello, addr[0], False)

    def _adopt(self, channel, hello, host, dialed):
        if hello.get('v') != PROTO or hello.get('node_id') == self.me:
            channel.close()
            return
        new_dialer = self.me if dialed else hello['node_id']
        if self.linked():
            if new_dialer > self.conn.dialer:
                channel.close()     # keep the existing one
                return
            old, self.conn = self.conn, None
            old.close('replaced by a newer connection')
            self._teardown_peer_state()
        conn = net.Connection(channel, host, self._on_message_thread, self._on_close_thread)
        conn.dialer = new_dialer
        conn.hello = hello
        self.conn = conn
        self.peer = hello
        self.peer_host = host
        self.focus_seq = max(self.focus_seq, int(hello.get('focus_seq', 0)))
        self.focus_owner = None
        self.driver = 'local'
        cache = self.cfg['peer_cache']
        cache.update({'name': hello.get('name'), 'color': hello.get('color')})
        if hello.get('screen'):
            cache['screen'] = hello['screen']
        self._adopt_shared(hello.get('shared'))
        C.save(self.cfg)
        conn.start()
        devices = self.inputs.describe_all()
        conn.send_json({'t': 'devices', 'add': devices, 'remove': []})
        log.info('connected to %s (%s)', hello.get('name'), host)
        self._refresh()

    def _on_close_thread(self, conn, reason):
        idle(self._closed, conn, reason)

    def _closed(self, conn, reason):
        if conn is not self.conn:
            return
        log.warning('lost connection to %s: %s', self.peer and self.peer.get('name'), reason)
        self.conn = None
        self._teardown_peer_state()
        self._refresh()

    def _teardown_peer_state(self):
        self.focus_owner = None
        self.driver = 'local'
        self.inputs.set_mode('local')
        for m in self.mirrors.values():
            m.close()
        self.mirrors.clear()
        if self.audio_conn:
            self.audio_conn.close('peer disconnected')
            self.audio_conn = None
        self.peer = None

    # ------------------------------------------------------------------ messages
    def _on_message_thread(self, conn, kind, data):
        if conn is not self.conn:
            return
        if kind == 'events':
            dev_id, events = data
            m = self.mirrors.get(dev_id)
            if m is not None:
                try:
                    m.write(events)
                except OSError as e:
                    log.warning('virtual device write failed: %s', e)
            if self.driver != 'peer':
                self.driver = 'peer'
                idle(self._update_cursor)
        elif kind == 'json':
            idle(self._on_json, conn, data)

    def _on_json(self, conn, msg):
        if conn is not self.conn:
            return
        t = msg.get('t')
        if t == 'devices':
            for dev_id in msg.get('remove', []):
                m = self.mirrors.pop(dev_id, None)
                if m:
                    m.close()
            for desc in msg.get('add', []):
                self._make_mirror(desc)
        elif t == 'focus':
            self._on_focus_msg(msg)
        elif t == 'screen':
            self.peer['screen'] = msg.get('screen')
            self.cfg['peer_cache']['screen'] = msg.get('screen')
            C.save(self.cfg)
            self._refresh()
        elif t == 'shared':
            self._adopt_shared(msg.get('shared'))
            self._refresh()

    def _make_mirror(self, desc):
        if len(self.mirrors) >= 32 and desc['id'] not in self.mirrors:
            log.warning('ignoring device %s: too many devices from the other machine', desc.get('name'))
            return
        old = self.mirrors.pop(desc['id'], None)
        if old:
            old.close()
        try:
            self.mirrors[desc['id']] = self.mirror_factory(desc, self.peer.get('name', 'peer'))
            log.info('created virtual %s for %s: %s', desc['kind'], self.peer.get('name'), desc['name'])
            self._mirror_error = None
        except Exception as e:
            self._mirror_error = 'cannot create virtual devices (%s). Run install.sh and log in again.' % e
            log.error(self._mirror_error)

    # ------------------------------------------------------------------ local input (input thread)
    def _on_local_frame(self, dev_id, events):
        c = self.conn
        if c is not None and not c.closed:
            c.send_events(dev_id, events)

    def _on_local_activity(self):
        if self.driver != 'local':
            self.driver = 'local'
            idle(self._update_cursor)

    def _on_local_devices(self, added, removed):
        c = self.conn
        if c is not None and not c.closed:
            c.send_json({'t': 'devices', 'add': added, 'remove': removed})

    def _on_hotkey(self):
        idle(self._pull_here)

    # ------------------------------------------------------------------ focus
    def _on_zone_hit(self, zone_id, x, y):
        if not self.linked() or self.focus_owner not in (None, self.me) or not self.peer_screen():
            return
        if self.inputs.any_button_down() or any(m.buttons_down() for m in self.mirrors.values()):
            self._update_zones(force=True)   # don't carry a drag across; re-arm
            return
        entry = L.entry_point(x, y, self.monitors, self.peer_screen(), self.shared()['layout'])
        by = self.me if self.driver == 'local' else self.peer_id()
        self._set_focus(self.peer_id(), self.focus_seq + 1, entry=entry, by=by, announce=True)

    def _pull_here(self):
        if not self.linked() or self.focus_owner == self.me:
            return
        self._set_focus(self.me, self.focus_seq + 1, entry=None, by=self.me, announce=True)

    def _on_focus_msg(self, msg):
        seq, owner = int(msg.get('seq', 0)), msg.get('owner')
        if owner not in (self.me, self.peer_id()):
            return
        if seq < self.focus_seq:
            return
        if seq == self.focus_seq and owner != self.focus_owner and self.focus_owner is not None \
                and owner > self.focus_owner:
            return   # simultaneous handover: the lower id wins on both sides
        entry = msg.get('entry')
        self._set_focus(owner, seq, entry=tuple(entry) if entry else None, by=msg.get('by'))

    def _set_focus(self, owner, seq, entry=None, by=None, announce=False):
        self.focus_owner, self.focus_seq = owner, seq
        if announce and self.linked():
            self.conn.send_json({'t': 'focus', 'seq': seq, 'owner': owner,
                                 'entry': list(entry) if entry else None, 'by': by})
        if owner == self.me:
            log.info('cursor is here')
            self.inputs.set_mode('local')
            self.driver = 'local' if by in (None, self.me) else 'peer'
            if entry is not None and self.monitors:
                b = L.bounds(self.monitors)
                self.shell.warp(b[0] + entry[0], b[1] + entry[1])
        else:
            log.info('cursor is on %s', self.peer and self.peer.get('name'))
            for m in self.mirrors.values():
                try:
                    m.reset()
                except OSError:
                    pass
            self.inputs.set_mode('remote')
        self._refresh()

    # ------------------------------------------------------------------ shell
    def _on_shell_available(self, ok):
        self._last_cursor = None
        if ok:
            self._reload_monitors()
        self._refresh()

    def _on_shell_layout(self):
        self._reload_monitors()
        self._refresh()

    def _reload_monitors(self):
        lay = self.shell.get_layout()
        if lay and lay.get('monitors'):
            self.monitors = lay['monitors']
            if self.linked():
                self.conn.send_json({'t': 'screen', 'screen': self.my_screen()})

    def _on_menu_action(self, action):
        if action == 'pull':
            self._pull_here()
        elif action.startswith('headphones:'):
            try:
                self.set_headphones(action.split(':', 1)[1])
            except ValueError as e:
                log.warning('%s', e)

    def _refresh(self):
        self._update_zones()
        self._update_cursor()
        self._update_audio()
        self._publish_status()

    def _update_zones(self, force=False):
        zones = []
        if self.linked() and self.focus_owner in (None, self.me) and self.monitors and self.peer_screen():
            zones = L.zones(self.monitors, self.peer_screen(), self.shared()['layout'])
        self.shell.set_zones(zones)

    def _update_cursor(self):
        if not self.linked():
            state = {'mode': 'off'}
        elif self.focus_owner not in (None, self.me):
            state = {'mode': 'hidden'}
        else:
            if self.focus_owner is None or self.driver == 'local':
                label, color = self.name, self.cfg['color']
            else:
                label, color = self.peer.get('name', 'Other'), self.peer.get('color', '#e0613a')
            state = {'mode': self.cfg['cursor'].get('style', 'full'), 'label': label, 'color': color}
        if state != self._last_cursor:
            self._last_cursor = state
            self.shell.set_cursor(state)

    # ------------------------------------------------------------------ audio
    def _update_audio(self):
        if not self.enable_audio:
            return
        hub = self.shared().get('headphones')
        send = (self.linked() and hub is not None and hub == self.peer_id() and self.focus_owner == self.me)
        self.streamer.set_active(bool(send))
        if not (self.linked() and hub == self.me and self.focus_owner == self.peer_id()):
            if self.audio_conn:
                self.audio_conn.close('cursor left')

    def _audio_connect(self):
        """Runs on the streamer thread."""
        host, peer = self.peer_host, self.peer
        if not host or not peer:
            raise ConnectionError('not connected')
        ch, _ = net.connect(host, int(peer.get('port', C.DEFAULT_PORT)), self.psk, self.hello('audio'))
        conn = net.Connection(ch, host, lambda *a: None, lambda *a: None, queue_size=25, drop_when_full=True)
        conn.start()
        return conn

    def _accept_audio(self, channel, hello, host):
        if not self.enable_audio or not self.linked() or hello.get('node_id') != self.peer_id():
            channel.close()
            return
        if self.audio_conn:
            self.audio_conn.close('replaced')
        receiver = self.receiver
        name = self.peer.get('name', 'other machine')
        self._audio_jobs.submit(receiver.start, name)
        jobs = self._audio_jobs

        def on_msg(c, kind, data):
            if kind == 'audio':
                receiver.write(data)

        def on_close(c, reason):
            jobs.submit(receiver.stop)
        conn = net.Connection(channel, host, on_msg, on_close)
        self.audio_conn = conn
        conn.start()
