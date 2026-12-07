"""Blip's background service. The same program runs on both computers.

Each computer has its own cursor, moved only by its own mouse and touchpad:

  * When your cursor reaches the edge that leads to the other computer, the GNOME Shell
    helper hides it and captures this computer's input. The service tells the other
    computer where the cursor enters ('enter'), then streams the captured input to it.
  * The other computer draws your cursor as a colored "visitor" with its own position.
    When the visitor reaches the edge leading back, it sends 'return' with the point
    where your cursor reappears here.
  * Either computer can have a visitor at any time, independently.

This module has no GTK dependency so it can run in tests without a display; the app
window (app.py) and the command line (cli.py) sit on top of it.
"""

import concurrent.futures
import hashlib
import json
import logging
import threading
import time

from gi.repository import Gio, GLib

from . import audio, config as C, layout as L, net

log = logging.getLogger('blip')

PROTO = 2
SERVICE_IFACE = 'io.github.cyborgcode.Blip.Service'
SERVICE_PATH = '/io/github/cyborgcode/Blip/Service'
SERVICE_XML = '''<node>
  <interface name="io.github.cyborgcode.Blip.Service">
    <method name="GetStatus"><arg type="s" name="json" direction="out"/></method>
    <method name="SetLayout">
      <arg type="s" name="side" direction="in"/>
      <arg type="i" name="offset" direction="in"/>
    </method>
    <method name="SetHeadphones"><arg type="s" name="where" direction="in"/></method>
    <method name="SetListen"><arg type="s" name="who" direction="in"/></method>
    <method name="Home"/>
    <method name="SetIdentity">
      <arg type="s" name="name" direction="in"/>
      <arg type="s" name="color" direction="in"/>
    </method>
    <method name="CreateCode"><arg type="s" name="code" direction="out"/></method>
    <method name="Pair"><arg type="s" name="code" direction="in"/></method>
  </interface>
</node>'''


def idle(fn, *args, priority=GLib.PRIORITY_DEFAULT):
    def run():
        try:
            fn(*args)
        except Exception:
            log.exception('error in %s', getattr(fn, '__name__', fn))
        return False
    GLib.idle_add(run, priority=priority)


class Service:
    def __init__(self, cfg, shell=None, enable_audio=True, enable_discovery=True, bus=None):
        self.cfg = cfg
        self.me = cfg['node_id']
        self.conn = None              # control connection (net.Connection)
        self.peer = None              # the peer's hello
        self.peer_host = None
        self.away = False             # my cursor is on the other computer's screen
        self.visitor = False          # the other computer's cursor is on my screen
        self.monitors = None
        self.primary = 0
        self.problem = None
        self._candidates = {}         # node id -> (ip, port, first_seen, last_seen)
        self._dialing = False
        self._last_dial = 0.0
        self._clip_seen = None
        self._exported = []

        self.listeners = []           # fn(status), called on the main thread on every change
        self.on_open = None           # fn(), the top-bar menu asked to open the window

        self.enable_audio = enable_audio and audio.available()
        self.enable_discovery = enable_discovery
        self.audio_conn = None
        self._audio_jobs = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self.streamer = audio.Streamer(self._audio_connect) if self.enable_audio else None
        self.receiver = audio.Receiver() if self.enable_audio else None
        self.server = None
        self.discovery = None
        self._psk = None

        if shell is None:
            from .shell import ShellClient
            shell = ShellClient(self, bus)
        self.shell = shell

    # ------------------------------------------------------------------ helpers
    @property
    def name(self):
        return self.cfg['name']

    def paired(self):
        return bool(self.cfg.get('code'))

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

    def peer_name(self):
        return (self.peer or {}).get('name') or self.cfg['peer_cache'].get('name') or 'the other computer'

    def hello(self, channel='control'):
        return {'t': 'hello', 'v': PROTO, 'channel': channel, 'node_id': self.me, 'name': self.name,
                'color': self.cfg['color'], 'port': self.cfg['port'], 'screen': self.my_screen(),
                'shared': self.shared()}

    def _home_point(self):
        """Center of the primary monitor, where a cursor goes when it is sent home."""
        if not self.monitors:
            return (-1, -1)
        m = self.monitors[self.primary] if 0 <= self.primary < len(self.monitors) else self.monitors[0]
        return (m['x'] + m['width'] // 2, m['y'] + m['height'] // 2)

    def _origin(self):
        b = L.bounds(self.monitors)
        return b[0], b[1]

    # ------------------------------------------------------------------ lifecycle
    def start(self):
        if self.enable_audio:
            try:
                audio.cleanup_leftovers()
            except Exception as e:
                log.warning('audio cleanup failed: %s', e)
        self._start_network()
        GLib.timeout_add(1000, self._tick)
        if getattr(self.shell, 'available', False):
            self._reload_monitors()
        self._refresh()

    def shutdown(self):
        log.info('shutting down')
        self._stop_network()
        if hasattr(self.shell, 'reset_sync'):
            self.shell.reset_sync()
        if self.streamer:
            self.streamer.set_active(False)
        if self.receiver:
            self.receiver.stop()
        time.sleep(0.2)

    def _start_network(self):
        if not self.paired() or self.server:
            return
        if not net.psk_supported():
            self.problem = 'This Python is too old for Blip (it needs Python 3.13 or newer).'
            return
        self._psk = C.psk_from_code(self.cfg['code'])
        try:
            self.server = net.Server(self.cfg['port'], self._psk, lambda ch: self.hello(ch), self._on_accept_thread)
        except OSError as e:
            self.problem = 'Cannot listen on port %d (%s). Is another copy of Blip running?' % (
                self.cfg['port'], e.strerror)
            log.error('%s', self.problem)
            return
        self.problem = None
        self.server.start()
        if self.enable_discovery:
            self.discovery = net.Discovery(C.DISCOVERY_PORT, C.group_id(self.cfg['code']), self.me, self.name,
                                           self.cfg['port'], self._on_discovered_thread)
            self.discovery.start()
        log.info('%s is ready (listening on port %d)', self.name, self.cfg['port'])

    def _stop_network(self):
        if self.conn:
            c, self.conn = self.conn, None
            c.close('stopping')
        self._teardown_peer_state()
        if self.server:
            self.server.stop()
            self.server = None
        if self.discovery:
            self.discovery.stop()
            self.discovery = None
        self._candidates.clear()

    # ------------------------------------------------------------------ pairing
    def create_code(self):
        """Make this the first computer: a new pairing code (replaces any old pairing)."""
        self._stop_network()
        self.cfg['code'] = C.new_pairing_code()
        C.touch_shared(self.cfg)    # this computer's arrangement wins when they first meet
        C.save(self.cfg)
        self._start_network()
        self._refresh()
        return self.cfg['code']

    def pair(self, code):
        """Join the pairing created on the other computer. Raises ValueError on a bad code."""
        code = C.format_code(C.normalize_code(code))
        self._stop_network()
        self.cfg['code'] = code
        C.save(self.cfg)
        self._start_network()
        self._refresh()

    def unpair(self):
        self._stop_network()
        self.cfg['code'] = None
        self.cfg['peer_cache'] = {'name': None, 'color': None, 'screen': None}
        C.save(self.cfg)
        self._refresh()

    # ------------------------------------------------------------------ D-Bus (command line)
    def export(self, connection):
        node = Gio.DBusNodeInfo.new_for_xml(SERVICE_XML)
        reg = connection.register_object(SERVICE_PATH, node.interfaces[0], self._dbus_call, None, None)
        self._exported.append((connection, reg))

    def unexport(self):
        for connection, reg in self._exported:
            connection.unregister_object(reg)
        self._exported.clear()

    def _dbus_call(self, conn, sender, path, iface, method, params, invocation):
        try:
            if method == 'GetStatus':
                invocation.return_value(GLib.Variant('(s)', (json.dumps(self.status()),)))
                return
            if method == 'SetLayout':
                side, offset = params.unpack()
                self.set_layout({'side': side, 'offset': int(offset)})
            elif method == 'SetHeadphones':
                self.set_headphones(params.unpack()[0])
            elif method == 'SetListen':
                self.set_listen(params.unpack()[0])
            elif method == 'Home':
                self.bring_home()
            elif method == 'SetIdentity':
                name, color = params.unpack()
                if name:
                    self.set_name(name)
                if color:
                    self.set_color(color)
            elif method == 'CreateCode':
                invocation.return_value(GLib.Variant('(s)', (self.create_code(),)))
                return
            elif method == 'Pair':
                self.pair(params.unpack()[0])
            invocation.return_value(None)
        except Exception as e:
            invocation.return_dbus_error('io.github.cyborgcode.Blip.Error', str(e))

    # ------------------------------------------------------------------ status
    def status(self):
        cache = self.cfg['peer_cache']
        peer = None
        if self.peer or cache.get('name'):
            p = self.peer or {}
            peer = {'id': self.peer_id() or cache.get('id'), 'name': p.get('name') or cache.get('name'),
                    'color': p.get('color') or cache.get('color'), 'screen': p.get('screen') or cache.get('screen'),
                    'host': self.peer_host}
        sh = self.shared()
        return {'running': True, 'paired': self.paired(), 'connected': self.linked(),
                'me': {'id': self.me, 'name': self.name, 'color': self.cfg['color'], 'screen': self.my_screen()},
                'peer': peer, 'layout': dict(sh['layout']), 'away': self.away, 'visitor': self.visitor,
                'headphones': sh.get('headphones'), 'listen': sh.get('listen') or sh.get('headphones'),
                'clipboard': bool(self.cfg.get('clipboard', True)), 'code': self.cfg.get('code'),
                'helper': bool(getattr(self.shell, 'available', False)),
                'helper_version': getattr(self.shell, 'version', 0), 'problem': self.problem,
                'audio': self.enable_audio}

    def _publish(self):
        st = self.status()
        helper_st = {k: st[k] for k in ('running', 'paired', 'connected', 'me', 'peer', 'visitor',
                                         'headphones', 'listen', 'clipboard')}
        self.shell.set_status(helper_st)
        for fn in list(self.listeners):
            try:
                fn(st)
            except Exception:
                log.exception('status listener failed')

    def _refresh(self):
        self._update_zones()
        self._update_audio()
        self._publish()

    # ------------------------------------------------------------------ settings
    def set_name(self, name):
        name = (name or '').strip()[:40]
        if not name or name == self.name:
            return
        self.cfg['name'] = name
        C.save(self.cfg)
        self._send({'t': 'info', 'name': self.name, 'color': self.cfg['color']})
        self._refresh()

    def set_color(self, color):
        color = C.resolve_color(color)
        if color == self.cfg['color']:
            return
        self.cfg['color'] = color
        C.save(self.cfg)
        self._send({'t': 'info', 'name': self.name, 'color': self.cfg['color']})
        self._refresh()

    def set_clipboard_sharing(self, on):
        self.cfg['clipboard'] = bool(on)
        C.save(self.cfg)
        self._refresh()

    def set_layout(self, lay):
        if lay['side'] not in L.SIDES:
            raise ValueError('side must be one of %s' % ', '.join(L.SIDES))
        self.shared()['layout'] = {'side': lay['side'], 'offset': int(lay['offset'])}
        self._shared_changed()

    def set_headphones(self, where):
        """where: 'here', 'there', 'off' or a node id."""
        node = self._resolve_node(where, allow_off=True)
        self.shared()['headphones'] = node
        self.shared()['listen'] = node      # start by hearing the computer they're plugged into
        self._shared_changed()

    def set_listen(self, who):
        """who: 'here', 'there', 'toggle' or a node id."""
        sh = self.shared()
        if not sh.get('headphones'):
            raise ValueError('say first which computer the headphones are plugged into')
        if who == 'toggle':
            cur = sh.get('listen') or sh['headphones']
            node = self.peer_id() if cur == self.me else self.me
            if node is None:
                raise ValueError('the other computer is not connected')
        else:
            node = self._resolve_node(who, allow_off=False)
        sh['listen'] = node
        self._shared_changed()

    def _resolve_node(self, where, allow_off):
        if where == 'here' or where == self.me:
            return self.me
        if where == 'there' or (where and where == self.peer_id()):
            pid = self.peer_id() or self.cfg['peer_cache'].get('id')
            if not pid:
                raise ValueError('the other computer has not connected yet')
            return pid
        if allow_off and where in ('off', 'none', '', None):
            return None
        raise ValueError("use 'here' or 'there'" + (" or 'off'" if allow_off else ''))

    def _shared_changed(self):
        C.touch_shared(self.cfg)
        C.save(self.cfg)
        self._send({'t': 'shared', 'shared': self.shared()})
        self._refresh()

    def _adopt_shared(self, theirs):
        """Take the peer's copy of the shared settings if it is newer. On a tie the lower
        node id wins, so both sides always end up with mirror-image layouts."""
        if not theirs or 'layout' not in theirs:
            return
        t_ts, m_ts = float(theirs.get('ts', 0)), float(self.shared().get('ts', 0))
        if t_ts < m_ts or (t_ts == m_ts and not (self.peer_id() and self.peer_id() < self.me)):
            return
        self.cfg['shared'] = {'layout': L.mirror(theirs['layout']), 'headphones': theirs.get('headphones'),
                              'listen': theirs.get('listen'), 'ts': float(theirs['ts'])}
        C.save(self.cfg)

    def _send(self, msg):
        if self.linked():
            self.conn.send_json(msg)

    # ------------------------------------------------------------------ connections
    def _on_discovered_thread(self, ip, port, node, name):
        idle(self._discovered, ip, port, node, name)

    def _discovered(self, ip, port, node, name):
        now = time.monotonic()
        first = node not in self._candidates
        seen = self._candidates.get(node, (None, None, now, now))
        self._candidates[node] = (ip, port, seen[2], now)
        if first and not self.linked():
            log.info('found %s at %s', name, ip)

    def _tick(self):
        now = time.monotonic()
        if not self.server or self.linked() or self._dialing or now - self._last_dial < 2.5:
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
        my_hello, psk = self.hello(), self._psk

        def dial():
            try:
                for h, p in targets:
                    try:
                        ch, hello = net.connect(h, p, psk, my_hello)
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
        ch = hello.get('channel')
        if ch == 'audio':
            idle(self._accept_audio, channel, hello, addr[0])
        elif ch == 'clip':
            self._receive_clip(channel, hello)
        else:
            idle(self._adopt, channel, hello, addr[0], False)

    def _adopt(self, channel, hello, host, dialed):
        if hello.get('v') != PROTO or hello.get('node_id') == self.me or not self.server:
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
        self.conn = conn
        self.peer = hello
        self.peer_host = host
        cache = self.cfg['peer_cache']
        cache.update({'id': hello['node_id'], 'name': hello.get('name'), 'color': hello.get('color')})
        if hello.get('screen'):
            cache['screen'] = hello['screen']
        self._adopt_shared(hello.get('shared'))
        C.save(self.cfg)
        conn.start()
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
        if self.away:
            self.away = False
            self.shell.capture(False, *self._home_point())
        if self.visitor:
            self.visitor = False
            self.shell.visitor_leave()
        if self.audio_conn:
            self.audio_conn.close('peer disconnected')
            self.audio_conn = None
        self.peer = None

    # ------------------------------------------------------------------ messages
    def _on_message_thread(self, conn, kind, data):
        # Everything goes through the main loop at one priority, so order is kept.
        idle(self._on_message, conn, kind, data, priority=GLib.PRIORITY_HIGH)

    def _on_message(self, conn, kind, data):
        if conn is not self.conn:
            return
        if kind == 'events':
            if self.visitor:
                self.shell.visitor_events(data)
            return
        if kind != 'json':
            return
        msg = data
        t = msg.get('t')
        if t == 'enter':
            self._visitor_enter(msg)
        elif t == 'return':
            self._cursor_back(msg)
        elif t == 'recall':
            if self.visitor:
                self.visitor = False
                self.shell.visitor_leave()
                self._refresh()
        elif t == 'screen':
            self.peer['screen'] = msg.get('screen')
            self.cfg['peer_cache']['screen'] = msg.get('screen')
            C.save(self.cfg)
            self._refresh()
        elif t == 'shared':
            self._adopt_shared(msg.get('shared'))
            self._refresh()
        elif t == 'info':
            self.peer['name'] = str(msg.get('name') or self.peer.get('name'))[:40]
            self.peer['color'] = msg.get('color') or self.peer.get('color')
            self.cfg['peer_cache'].update({'name': self.peer['name'], 'color': self.peer['color']})
            C.save(self.cfg)
            self._refresh()

    # ------------------------------------------------------------------ your cursor
    def on_zone_hit(self, x, y):
        """The helper saw my cursor reach the edge and has already started capturing."""
        if not self.linked() or self.away or not self.peer_screen() or not self.monitors:
            self.shell.capture(False, *self._nudge_inside(x, y))
            self._update_zones()
            return
        entry = L.entry_point(x, y, self.monitors, self.peer_screen(), self.shared()['layout'])
        self.conn.send_json({'t': 'enter', 'x': entry[0], 'y': entry[1]})
        self.away = True
        log.info('my cursor went to %s', self.peer_name())
        self._refresh()

    def _nudge_inside(self, x, y, by=8):
        side = self.shared()['layout']['side']
        dx, dy = {'right': (-by, 0), 'left': (by, 0), 'bottom': (0, -by), 'top': (0, by)}[side]
        return x + dx, y + dy

    def on_local_events(self, events):
        if self.away and self.linked():
            self.conn.send_events(events)

    def _cursor_back(self, msg):
        if not self.away:
            return
        self.away = False
        x, y = int(msg.get('x', -1)), int(msg.get('y', -1))
        if x >= 0 and y >= 0 and self.monitors:
            ox, oy = self._origin()
            target = (ox + x, oy + y)
        else:
            target = self._home_point()
        self.shell.capture(False, *target)
        log.info('my cursor is back')
        self._refresh()

    def bring_home(self):
        """Ctrl+Alt+Shift+Esc: take my cursor back from the other computer."""
        if not self.away:
            return
        self.away = False
        self._send({'t': 'recall'})
        self.shell.capture(False, *self._home_point())
        log.info('brought my cursor home')
        self._refresh()

    # ------------------------------------------------------------------ the visitor
    def _visitor_enter(self, msg):
        if not self.monitors:
            return
        ox, oy = self._origin()
        self.visitor = True
        self.shell.visitor_enter(self.peer.get('name', 'Other'), self.peer.get('color', '#e0613a'),
                                 ox + int(msg.get('x', 0)), oy + int(msg.get('y', 0)))
        self._refresh()

    def on_visitor_zone_hit(self, x, y):
        if not self.visitor:
            return
        self.visitor = False
        self.shell.visitor_leave()
        if self.linked() and self.peer_screen() and self.monitors:
            entry = L.entry_point(x, y, self.monitors, self.peer_screen(), self.shared()['layout'])
            self.conn.send_json({'t': 'return', 'x': entry[0], 'y': entry[1]})
        else:
            self._send({'t': 'return', 'x': -1, 'y': -1})
        self._refresh()

    # ------------------------------------------------------------------ helper events
    def on_shell_available(self, ok):
        if ok:
            self._reload_monitors()
        else:
            # The helper is gone (disabled, screen locked, crashed): nothing is captured
            # or drawn any more, so both cursors go home.
            if self.away:
                self.away = False
                self._send({'t': 'recall'})
            if self.visitor:
                self.visitor = False
                self._send({'t': 'return', 'x': -1, 'y': -1})
        self._refresh()

    def on_layout_changed(self):
        self._reload_monitors()
        self._refresh()

    def on_action(self, name):
        if name == 'home':
            self.bring_home()
        elif name == 'open':
            if self.on_open:
                self.on_open()
        elif name == 'listen-toggle' or name.startswith('listen:'):
            try:
                self.set_listen('toggle' if name == 'listen-toggle' else name.split(':', 1)[1])
            except ValueError as e:
                log.info('%s', e)

    def _reload_monitors(self):
        lay = self.shell.get_layout()
        if lay and lay.get('monitors'):
            self.monitors = lay['monitors']
            self.primary = int(lay.get('primary') or 0)
            self._send({'t': 'screen', 'screen': self.my_screen()})

    def _update_zones(self):
        zones = []
        if self.linked() and self.monitors and self.peer_screen():
            zones = L.zones(self.monitors, self.peer_screen(), self.shared()['layout'])
        self.shell.set_zones(zones)

    # ------------------------------------------------------------------ clipboard
    def on_clipboard(self, mime, data):
        if not self.linked() or not self.cfg.get('clipboard', True) or len(data) > net.MAX_CLIP:
            return
        digest = hashlib.sha256(mime.encode() + b'\0' + data).digest()
        if digest == self._clip_seen:
            return              # what we just received from the other computer
        self._clip_seen = digest
        host, port, psk, my_hello = self.peer_host, int(self.peer.get('port', C.DEFAULT_PORT)), self._psk, \
            self.hello('clip')

        def send():
            try:
                ch, _ = net.connect(host, port, psk, my_hello, timeout=6)
                try:
                    net.send_frame(ch, net.KIND_CLIP, net.encode_clip(mime, data))
                    ch.recv()       # wait until the other side has read it and closed
                finally:
                    ch.close()
            except Exception as e:
                log.warning('could not send the clipboard: %s', e)
        threading.Thread(target=send, name='blip-clip', daemon=True).start()

    def _receive_clip(self, channel, hello):
        """Runs on the server's connection thread."""
        try:
            kind, payload = net.recv_frame(channel, limit=net.MAX_CLIP + 300)
            if kind == net.KIND_CLIP:
                mime, data = net.decode_clip(payload)
                idle(self._apply_clip, hello.get('node_id'), mime, data)
        except Exception as e:
            log.warning('clipboard transfer failed: %s', e)
        finally:
            channel.close()

    def _apply_clip(self, node, mime, data):
        if node != self.peer_id() or not self.cfg.get('clipboard', True):
            return
        if mime not in ('text/plain;charset=utf-8', 'image/png'):
            return
        self._clip_seen = hashlib.sha256(mime.encode() + b'\0' + data).digest()
        self.shell.set_clipboard(mime, data)

    # ------------------------------------------------------------------ sound
    def _update_audio(self):
        if not self.enable_audio:
            return
        sh = self.shared()
        hub, listen = sh.get('headphones'), sh.get('listen') or sh.get('headphones')
        send = self.linked() and hub is not None and hub == self.peer_id() and listen == self.me
        self.streamer.set_active(bool(send))
        if not (self.linked() and hub == self.me and listen == self.peer_id()):
            if self.audio_conn:
                self.audio_conn.close('switched back')
                self.audio_conn = None

    def _audio_connect(self):
        """Runs on the streamer thread."""
        host, peer, psk = self.peer_host, self.peer, self._psk
        if not host or not peer:
            raise ConnectionError('not connected')
        ch, _ = net.connect(host, int(peer.get('port', C.DEFAULT_PORT)), psk, self.hello('audio'))
        conn = net.Connection(ch, host, lambda *a: None, lambda *a: None, queue_size=25, drop_when_full=True)
        conn.start()
        return conn

    def _accept_audio(self, channel, hello, host):
        sh = self.shared()
        listen = sh.get('listen') or sh.get('headphones')
        if not self.enable_audio or not self.linked() or hello.get('node_id') != self.peer_id() \
                or sh.get('headphones') != self.me or listen != self.peer_id():
            channel.close()
            return
        if self.audio_conn:
            self.audio_conn.close('replaced')
        receiver = self.receiver
        name = self.peer.get('name', 'the other computer')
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
