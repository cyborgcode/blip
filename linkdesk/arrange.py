"""'Arrange screens' window: drag the other machine's screen to where it physically sits,
like GNOME's Displays settings. The cursor crosses wherever the two screens touch."""

import json
import math
import sys

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('PangoCairo', '1.0')
import cairo  # noqa: E402
from gi.repository import Adw, Gio, GLib, Gtk, PangoCairo  # noqa: E402

from . import layout as L  # noqa: E402

DAEMON_BUS = 'io.github.linkdesk.Daemon'
DAEMON_PATH = '/io/github/linkdesk/Daemon'
MARGIN = 28


def _rgb(hex_color):
    h = hex_color.lstrip('#')
    if len(h) == 3:
        h = ''.join(c * 2 for c in h)
    n = int(h, 16)
    return ((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255


def _rounded(cr, x, y, w, h, r):
    r = min(r, w / 2, h / 2)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


class ArrangeWindow(Adw.ApplicationWindow):
    def __init__(self, app, status, bus):
        super().__init__(application=app, title='Arrange screens', default_width=820, default_height=560)
        self.bus = bus
        me = status['me']
        peer = status.get('peer') or {}
        self.me_name, self.me_color = me['name'], me['color']
        self.peer_name = peer.get('name') or 'Other machine'
        self.peer_color = peer.get('color') or '#e0613a'
        self.my_size = (me['screen']['w'], me['screen']['h']) if me.get('screen') else (1920, 1080)
        self.peer_known = bool(peer.get('screen'))
        self.peer_size = (peer['screen']['w'], peer['screen']['h']) if self.peer_known else (1920, 1080)
        self.layout = dict(status['layout'])
        self._drag_from = None
        self._xf = (1.0, 0.0, 0.0)

        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        apply_btn = Gtk.Button(label='Apply')
        apply_btn.add_css_class('suggested-action')
        apply_btn.connect('clicked', self._apply)
        header.pack_end(apply_btn)
        view.add_top_bar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=12, margin_bottom=18, margin_start=18, margin_end=18)
        hint = Gtk.Label(label='Drag the other screen to where it sits on your desk. '
                               'The cursor moves across wherever the two screens touch.',
                         wrap=True, xalign=0)
        hint.add_css_class('dim-label')
        box.append(hint)

        self.area = Gtk.DrawingArea(hexpand=True, vexpand=True, content_width=640, content_height=380)
        self.area.set_draw_func(self._draw)
        drag = Gtk.GestureDrag()
        drag.connect('drag-begin', self._drag_begin)
        drag.connect('drag-update', self._drag_update)
        drag.connect('drag-end', lambda *a: setattr(self, '_drag_from', None))
        self.area.add_controller(drag)
        box.append(self.area)

        self.info = Gtk.Label(xalign=0, wrap=True)
        box.append(self.info)
        view.set_content(box)
        self.set_content(view)
        self._update_info()

    # geometry ---------------------------------------------------------------
    def _transform(self, aw, ah):
        W, H = self.my_size
        w, h = self.peer_size
        span_w, span_h = W + 2 * w, H + 2 * h
        s = min((aw - 2 * MARGIN) / span_w, (ah - 2 * MARGIN) / span_h)
        ox = aw / 2 - W * s / 2
        oy = ah / 2 - H * s / 2
        self._xf = (s, ox, oy)
        return self._xf

    def _peer_origin(self):
        return L.peer_origin(self.my_size, self.peer_size, self.layout)

    def _draw(self, area, cr, aw, ah):
        s, ox, oy = self._transform(aw, ah)
        dark = Adw.StyleManager.get_default().get_dark()
        fg = (1, 1, 1) if dark else (0.13, 0.13, 0.15)
        W, H = self.my_size
        w, h = self.peer_size
        px, py = self._peer_origin()

        def screen(x, y, sw, sh, name, color, dashed):
            X, Y, SW, SH = ox + x * s, oy + y * s, sw * s, sh * s
            _rounded(cr, X + 2, Y + 2, SW - 4, SH - 4, 10)
            r, g, b = _rgb(color)
            cr.set_source_rgba(r, g, b, 0.16 if dark else 0.10)
            cr.fill_preserve()
            cr.set_source_rgba(r, g, b, 1)
            cr.set_line_width(2.5)
            if dashed:
                cr.set_dash([7, 5])
            cr.stroke()
            cr.set_dash([])
            for i, (text, size, alpha) in enumerate(((name, 15, 1.0), ('%d × %d' % (sw, sh), 11, 0.65))):
                lay = self.area.create_pango_layout(None)
                lay.set_markup('<span size="%d" weight="%s">%s</span>' % (
                    size * 1024, 'bold' if i == 0 else 'normal', GLib.markup_escape_text(text)), -1)
                tw, th = lay.get_pixel_size()
                cr.set_source_rgba(*fg, alpha)
                cr.move_to(X + SW / 2 - tw / 2, Y + SH / 2 - th + i * (th + 4) - (2 if i == 0 else 0))
                PangoCairo.show_layout(cr, lay)

        screen(0, 0, W, H, self.me_name + ' (this one)', self.me_color, False)
        screen(px, py, w, h, self.peer_name, self.peer_color, not self.peer_known)

        # Highlight the shared edge, where the cursor crosses.
        side = self.layout['side']
        if side in ('left', 'right'):
            x = W if side == 'right' else 0
            y0, y1 = max(0, py), min(H, py + h)
            seg = ((x, y0), (x, y1)) if y1 > y0 else None
        else:
            y = H if side == 'bottom' else 0
            x0, x1 = max(0, px), min(W, px + w)
            seg = ((x0, y), (x1, y)) if x1 > x0 else None
        if seg:
            cr.set_source_rgba(0.21, 0.52, 0.89, 1)
            cr.set_line_width(5)
            cr.set_line_cap(cairo.LineCap.ROUND)
            cr.move_to(ox + seg[0][0] * s, oy + seg[0][1] * s)
            cr.line_to(ox + seg[1][0] * s, oy + seg[1][1] * s)
            cr.stroke()

    # dragging ---------------------------------------------------------------
    def _drag_begin(self, gesture, x, y):
        s, ox, oy = self._xf
        px, py = self._peer_origin()
        w, h = self.peer_size
        X, Y = ox + px * s, oy + py * s
        if X <= x <= X + w * s and Y <= y <= Y + h * s:
            self._drag_from = (px, py)
        else:
            self._drag_from = None
            gesture.set_state(Gtk.EventSequenceState.DENIED)

    def _drag_update(self, gesture, dx, dy):
        if not self._drag_from:
            return
        s = self._xf[0]
        px = self._drag_from[0] + dx / s
        py = self._drag_from[1] + dy / s
        lay = L.snap(self.my_size, self.peer_size, px, py)
        # Gentle magnets for "aligned at start / centered / aligned at end".
        W, H = self.my_size
        w, h = self.peer_size
        along, other = (H, h) if lay['side'] in ('left', 'right') else (W, w)
        for target in (0, (along - other) // 2, along - other):
            if abs(lay['offset'] - target) < 0.04 * max(along, other):
                lay['offset'] = int(target)
                break
        self.layout = lay
        self.area.queue_draw()
        self._update_info()

    def _update_info(self):
        side, off = self.layout['side'], self.layout['offset']
        text = '%s is to the %s of %s' % (self.peer_name, side, self.me_name) if side in ('left', 'right') \
            else '%s is %s %s' % (self.peer_name, 'above' if side == 'top' else 'below', self.me_name)
        if off:
            text += ', shifted %+d px' % off
        text += '.'
        if not self.peer_known:
            text += '  (Its real size shows up once the two machines have connected.)'
        self.info.set_text(text)

    def _apply(self, *_):
        try:
            self.bus.call_sync(DAEMON_BUS, DAEMON_PATH, DAEMON_BUS, 'SetLayout',
                               GLib.Variant('(si)', (self.layout['side'], int(self.layout['offset']))),
                               None, Gio.DBusCallFlags.NONE, 3000, None)
        except GLib.Error as e:
            _error(self, 'Could not save the arrangement', e.message)
            return
        self.close()


def _error(parent, title, body):
    dlg = Adw.AlertDialog(heading=title, body=body)
    dlg.add_response('ok', 'OK')
    dlg.present(parent)


def get_status(bus):
    res = bus.call_sync(DAEMON_BUS, DAEMON_PATH, DAEMON_BUS, 'GetStatus', None,
                        GLib.VariantType.new('(s)'), Gio.DBusCallFlags.NONE, 3000, None)
    return json.loads(res.unpack()[0])


def main():
    app = Adw.Application(application_id='io.github.linkdesk.Arrange')

    def activate(app):
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        try:
            status = get_status(bus)
        except GLib.Error:
            win = Adw.ApplicationWindow(application=app, title='LinkDesk', default_width=420, default_height=200)
            win.present()
            dlg = Adw.AlertDialog(heading='LinkDesk is not running',
                                  body='Start it with:  systemctl --user start linkdesk')
            dlg.add_response('ok', 'OK')
            dlg.connect('response', lambda *a: win.close())
            dlg.present(win)
            return
        ArrangeWindow(app, status, bus).present()

    app.connect('activate', activate)
    return app.run([sys.argv[0]])
