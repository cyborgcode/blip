"""'Arrange screens': drag the other computer's screen to where it sits on your desk,
like GNOME's Displays settings. The cursors cross wherever the two screens touch."""

import math

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('Pango', '1.0')
gi.require_version('PangoCairo', '1.0')
import cairo  # noqa: E402
from gi.repository import Adw, GLib, Gtk, Pango, PangoCairo  # noqa: E402

from . import layout as L  # noqa: E402

MARGIN = 28


def _rgb(hex_color):
    h = (hex_color or '#2f7de1').lstrip('#')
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


def describe(layout, me, peer):
    side, off = layout['side'], layout['offset']
    if side in ('left', 'right'):
        text = '%s is to the %s of %s' % (peer, side, me)
    else:
        text = '%s is %s %s' % (peer, 'above' if side == 'top' else 'below', me)
    return text


class ArrangeDialog(Adw.Dialog):
    def __init__(self, status, on_apply):
        super().__init__(title='Arrange screens', content_width=800, content_height=580)
        self.on_apply = on_apply
        me = status['me']
        peer = status.get('peer') or {}
        self.me_name, self.me_color = me['name'], me['color']
        self.peer_name = peer.get('name') or 'Other computer'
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
                      margin_top=6, margin_bottom=18, margin_start=18, margin_end=18)
        hint = Gtk.Label(label='Drag the other screen to where it sits on your desk. '
                               'The cursors cross wherever the two screens touch.', wrap=True, xalign=0)
        hint.add_css_class('dim-label')
        box.append(hint)

        self.area = Gtk.DrawingArea(hexpand=True, vexpand=True, content_width=640, content_height=360)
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
        self.set_child(view)
        self._update_info()

    def _transform(self, aw, ah):
        W, H = self.my_size
        w, h = self.peer_size
        span_w, span_h = W + 2 * w, H + 2 * h
        s = min((aw - 2 * MARGIN) / span_w, (ah - 2 * MARGIN) / span_h)
        self._xf = (s, aw / 2 - W * s / 2, ah / 2 - H * s / 2)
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
            # Two centered lines (name, size) that always stay inside the screen, whatever
            # the text size setting: long names are cut with "…", and the size line is
            # left out when the screen is drawn too small for both.
            lines = []
            for text, size, bold, alpha in ((name, 15, True, 1.0), ('%d × %d' % (sw, sh), 11, False, 0.65)):
                lay = self.area.create_pango_layout(None)
                lay.set_markup('<span size="%d" weight="%s">%s</span>' % (
                    size * 1024, 'bold' if bold else 'normal', GLib.markup_escape_text(text)), -1)
                lay.set_width(int(max(SW - 16, 1) * Pango.SCALE))
                lay.set_ellipsize(Pango.EllipsizeMode.END)
                lay.set_alignment(Pango.Alignment.CENTER)
                lines.append((lay, alpha))
            heights = [lay.get_pixel_size()[1] for lay, _ in lines]
            if sum(heights) + 4 > SH - 8:
                lines, heights = lines[:1], heights[:1]
            y = Y + SH / 2 - (sum(heights) + 4 * (len(lines) - 1)) / 2
            for (lay, alpha), th in zip(lines, heights):
                if th > SH - 4:
                    break           # not even the name fits; the color still tells them apart
                cr.set_source_rgba(*fg, alpha)
                cr.move_to(X + 8, y)
                PangoCairo.show_layout(cr, lay)
                y += th + 4

        screen(0, 0, W, H, self.me_name + ' (this one)', self.me_color, False)
        screen(px, py, w, h, self.peer_name, self.peer_color, not self.peer_known)

        # Highlight the shared edge, where the cursors cross.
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
        lay = L.snap(self.my_size, self.peer_size, self._drag_from[0] + dx / s, self._drag_from[1] + dy / s)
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
        text = describe(self.layout, self.me_name, self.peer_name)
        if self.layout['offset']:
            text += ', shifted %+d px' % self.layout['offset']
        text += '.'
        if not self.peer_known:
            text += '  (Its real size shows up once the two computers have connected.)'
        self.info.set_text(text)

    def _apply(self, *_):
        self.on_apply(dict(self.layout))
        self.close()
