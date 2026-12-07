"""Talks to the LinkDesk GNOME Shell extension over the session bus.

The extension is the only thing on GNOME/Wayland that can read the global pointer
position, warp it, watch screen edges and draw an overlay above every window.
All methods must be called from the GLib main thread.
"""

import json
import logging

from gi.repository import Gio, GLib

log = logging.getLogger('linkdesk.shell')

BUS_NAME = 'io.github.linkdesk.Shell'
OBJ_PATH = '/io/github/linkdesk/Shell'
IFACE = 'io.github.linkdesk.Shell'


class ShellClient:
    def __init__(self, on_zone_hit, on_layout_changed, on_available, on_menu_action):
        self.on_zone_hit = on_zone_hit
        self.on_layout_changed = on_layout_changed
        self.on_available = on_available
        self.on_menu_action = on_menu_action
        self.available = False
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.bus.signal_subscribe(BUS_NAME, IFACE, None, OBJ_PATH, None,
                                  Gio.DBusSignalFlags.NONE, self._on_signal)
        Gio.bus_watch_name_on_connection(self.bus, BUS_NAME, Gio.BusNameWatcherFlags.NONE,
                                         self._appeared, self._vanished)

    def _appeared(self, *_):
        self.available = True
        log.info('GNOME Shell extension connected')
        self.on_available(True)

    def _vanished(self, *_):
        if self.available:
            log.warning('GNOME Shell extension went away')
        self.available = False
        self.on_available(False)

    def _on_signal(self, conn, sender, path, iface, signal, params):
        args = params.unpack()
        if signal == 'ZoneHit':
            self.on_zone_hit(args[0], args[1], args[2])
        elif signal == 'LayoutChanged':
            self.on_layout_changed()
        elif signal == 'MenuAction':
            self.on_menu_action(args[0])

    def _call_sync(self, method, params=None, reply=None):
        return self.bus.call_sync(BUS_NAME, OBJ_PATH, IFACE, method, params,
                                  GLib.VariantType.new(reply) if reply else None,
                                  Gio.DBusCallFlags.NONE, 1500, None)

    def _call_async(self, method, params=None):
        if not self.available:
            return

        def done(bus, res):
            try:
                bus.call_finish(res)
            except GLib.Error as e:
                log.debug('%s failed: %s', method, e.message)
        self.bus.call(BUS_NAME, OBJ_PATH, IFACE, method, params, None,
                      Gio.DBusCallFlags.NONE, 1500, None, done)

    def get_layout(self):
        """{'monitors': [{x, y, width, height, scale}, ...]} or None."""
        if not self.available:
            return None
        try:
            res = self._call_sync('GetLayout', None, '(s)')
            return json.loads(res.unpack()[0])
        except GLib.Error as e:
            log.warning('GetLayout failed: %s', e.message)
            return None

    def get_pointer(self):
        try:
            return tuple(self._call_sync('GetPointer', None, '(iiu)').unpack())
        except GLib.Error:
            return None

    def warp(self, x, y):
        self._call_async('WarpPointer', GLib.Variant('(ii)', (int(x), int(y))))

    def set_zones(self, zones):
        self._call_async('SetZones', GLib.Variant('(s)', (json.dumps(zones),)))

    def set_cursor(self, state):
        self._call_async('SetCursor', GLib.Variant('(s)', (json.dumps(state),)))

    def set_status(self, status):
        self._call_async('SetStatus', GLib.Variant('(s)', (json.dumps(status),)))

    def reset_sync(self):
        """Restore the normal cursor before exiting."""
        if not self.available:
            return
        for method, arg in (('SetZones', '[]'), ('SetCursor', '{"mode": "off"}'),
                            ('SetStatus', '{"connected": false, "stopped": true}')):
            try:
                self._call_sync(method, GLib.Variant('(s)', (arg,)))
            except GLib.Error:
                pass
