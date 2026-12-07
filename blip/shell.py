"""Talks to Blip's GNOME Shell helper over the session bus.

The helper is the only thing on GNOME/Wayland that can watch the screen edges, capture
input, draw the other computer's cursor above every window and click for it.
All methods must be called from the GLib main thread.
"""

import json
import logging

from gi.repository import Gio, GLib

log = logging.getLogger('blip.shell')

BUS_NAME = 'io.github.cyborgcode.Blip.Shell'
OBJ_PATH = '/io/github/cyborgcode/Blip/Shell'
IFACE = 'io.github.cyborgcode.Blip.Shell'


class ShellClient:
    """handlers: an object with on_shell_available(ok), on_zone_hit(x, y),
    on_visitor_zone_hit(x, y), on_local_events(events), on_action(name),
    on_layout_changed(), on_clipboard(mime, data)."""

    def __init__(self, handlers, bus=None):
        self.h = handlers
        self.available = False
        self.version = 0
        self.bus = bus or Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.bus.signal_subscribe(BUS_NAME, IFACE, None, OBJ_PATH, None,
                                  Gio.DBusSignalFlags.NONE, self._on_signal)
        Gio.bus_watch_name_on_connection(self.bus, BUS_NAME, Gio.BusNameWatcherFlags.NONE,
                                         self._appeared, self._vanished)

    def _appeared(self, *_):
        self.available = True
        try:
            self.version = self._call_sync('GetVersion', None, '(u)').unpack()[0]
        except GLib.Error:
            self.version = 0
        log.info('GNOME Shell helper connected (version %s)', self.version)
        self.h.on_shell_available(True)

    def _vanished(self, *_):
        if self.available:
            log.warning('GNOME Shell helper went away')
        self.available = False
        self.h.on_shell_available(False)

    def _on_signal(self, conn, sender, path, iface, signal, params):
        if signal == 'LocalEvents':
            self.h.on_local_events(params.unpack()[0])
            return
        args = params.unpack() if params is not None else ()
        if signal == 'ZoneHit':
            self.h.on_zone_hit(args[0], args[1])
        elif signal == 'VisitorZoneHit':
            self.h.on_visitor_zone_hit(args[0], args[1])
        elif signal == 'Action':
            self.h.on_action(args[0])
        elif signal == 'LayoutChanged':
            self.h.on_layout_changed()
        elif signal == 'ClipboardChanged':
            self.h.on_clipboard(args[0], bytes(args[1]))

    def _call_sync(self, method, params=None, reply=None, timeout=1500):
        return self.bus.call_sync(BUS_NAME, OBJ_PATH, IFACE, method, params,
                                  GLib.VariantType.new(reply) if reply else None,
                                  Gio.DBusCallFlags.NO_AUTO_START, timeout, None)

    def _call_async(self, method, params=None):
        if not self.available:
            return

        def done(bus, res):
            try:
                bus.call_finish(res)
            except GLib.Error as e:
                log.debug('%s failed: %s', method, e.message)
        self.bus.call(BUS_NAME, OBJ_PATH, IFACE, method, params, None,
                      Gio.DBusCallFlags.NO_AUTO_START, 3000, None, done)

    def get_layout(self):
        """{'monitors': [{x, y, width, height, scale}, ...], 'primary': index} or None."""
        if not self.available:
            return None
        try:
            return json.loads(self._call_sync('GetLayout', None, '(s)').unpack()[0])
        except GLib.Error as e:
            log.warning('GetLayout failed: %s', e.message)
            return None

    def set_zones(self, zones):
        self._call_async('SetZones', GLib.Variant('(s)', (json.dumps(zones),)))

    def set_status(self, status):
        self._call_async('SetStatus', GLib.Variant('(s)', (json.dumps(status),)))

    def capture(self, on, x=-1, y=-1):
        self._call_async('Capture', GLib.Variant('(bii)', (bool(on), int(x), int(y))))

    def visitor_enter(self, name, color, x, y):
        self._call_async('VisitorEnter', GLib.Variant('(s)', (json.dumps(
            {'name': name, 'color': color, 'x': x, 'y': y}),)))

    def visitor_events(self, events):
        self._call_async('VisitorEvents', GLib.Variant('(a(uidd))', (
            [(int(t), int(c), float(a), float(b)) for t, c, a, b in events],)))

    def visitor_leave(self):
        self._call_async('VisitorLeave')

    def set_clipboard(self, mime, data):
        self._call_async('SetClipboard', GLib.Variant('(say)', (mime, data)))

    def reset_sync(self):
        """Give the cursor back and clear everything before the app exits."""
        if not self.available:
            return
        for method, params in (('SetZones', GLib.Variant('(s)', ('[]',))),
                               ('Capture', GLib.Variant('(bii)', (False, -1, -1))),
                               ('VisitorLeave', None),
                               ('SetStatus', GLib.Variant('(s)', ('null',)))):
            try:
                self._call_sync(method, params)
            except GLib.Error:
                pass
