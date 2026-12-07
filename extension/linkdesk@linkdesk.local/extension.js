// LinkDesk GNOME Shell extension.
//
// On Wayland only the compositor knows where the pointer is, can move it, and can draw
// above every window. This extension exposes exactly that to the LinkDesk daemon over
// D-Bus, and draws the labeled cursor (colored arrow + name pill).

import Cairo from 'cairo';
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const BUS_NAME = 'io.github.linkdesk.Shell';
const OBJ_PATH = '/io/github/linkdesk/Shell';
const DAEMON_BUS = 'io.github.linkdesk.Daemon';

const IFACE_XML = `<node>
  <interface name="io.github.linkdesk.Shell">
    <method name="GetLayout"><arg type="s" name="json" direction="out"/></method>
    <method name="GetPointer">
      <arg type="i" name="x" direction="out"/>
      <arg type="i" name="y" direction="out"/>
      <arg type="u" name="mods" direction="out"/>
    </method>
    <method name="WarpPointer">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="SetZones"><arg type="s" name="json" direction="in"/></method>
    <method name="SetCursor"><arg type="s" name="json" direction="in"/></method>
    <method name="SetStatus"><arg type="s" name="json" direction="in"/></method>
    <signal name="ZoneHit">
      <arg type="s" name="id"/>
      <arg type="i" name="x"/>
      <arg type="i" name="y"/>
    </signal>
    <signal name="LayoutChanged"/>
    <signal name="MenuAction"><arg type="s" name="action"/></signal>
  </interface>
</node>`;

// Pointer shape: a kite with its tip at (0, 0), drawn PAD px inside the canvas.
const PAD = 3;
const ARROW = [[0, 0], [20.5, 8], [11, 11], [8, 20.5]];
const CANVAS = 30;
const BUTTONS = Clutter.ModifierType.BUTTON1_MASK | Clutter.ModifierType.BUTTON2_MASK |
    Clutter.ModifierType.BUTTON3_MASK;

function safeColor(c) {
    return /^#[0-9a-fA-F]{3}([0-9a-fA-F]{3})?$/.test(c ?? '') ? c : '#2f7de1';
}

function rgb(hex) {
    let h = safeColor(hex).slice(1);
    if (h.length === 3)
        h = h.split('').map(ch => ch + ch).join('');
    const n = parseInt(h, 16);
    return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255];
}

function uiScale() {
    return St.ThemeContext.get_for_stage(global.stage).scale_factor;
}

class CursorOverlay {
    constructor() {
        this._mode = 'off';
        this._color = '#2f7de1';
        this._inhibited = false;
        this._unredirectOff = false;

        this._tracker = global.backend.get_cursor_tracker();
        this._seat = global.stage.context.get_backend().get_default_seat();

        this.actor = new St.Widget({reactive: false, can_focus: false, visible: false});
        this._arrow = new St.DrawingArea({reactive: false});
        this._arrow.connect('repaint', area => this._paint(area));
        this._pill = new St.Label({style_class: 'linkdesk-pill', reactive: false, text: ''});
        this.actor.add_child(this._arrow);
        this.actor.add_child(this._pill);

        Main.layoutManager.uiGroup.add_child(this.actor);
        Main.layoutManager.uiGroup.connectObject('child-added', () => this._raise(), this);
        this._tracker.connectObject('position-invalidated', () => this._sync(), this);
    }

    _paint(area) {
        const cr = area.get_context();
        const s = uiScale();
        const [r, g, b] = rgb(this._color);
        const path = () => {
            cr.moveTo(ARROW[0][0], ARROW[0][1]);
            for (let i = 1; i < ARROW.length; i++)
                cr.lineTo(ARROW[i][0], ARROW[i][1]);
            cr.closePath();
        };
        cr.scale(s, s);
        cr.translate(PAD, PAD);
        cr.setLineJoin(Cairo.LineJoin.ROUND);

        cr.save();
        cr.translate(0.8, 1.4);
        path();
        cr.setSourceRGBA(0, 0, 0, 0.3);
        cr.fill();
        cr.restore();

        path();
        cr.setSourceRGBA(r, g, b, 1);
        cr.fillPreserve();
        cr.setLineWidth(1.6);
        cr.setSourceRGBA(1, 1, 1, 0.95);
        cr.stroke();
        cr.$dispose();
    }

    _raise() {
        const parent = this.actor.get_parent();
        if (parent && parent.get_last_child() !== this.actor)
            parent.set_child_above_sibling(this.actor, null);
    }

    _sync() {
        if (!this.actor.visible)
            return;
        const [x, y] = global.get_pointer();
        const s = uiScale();
        this.actor.set_position(x - PAD * s, y - PAD * s);
    }

    setState(st) {
        const mode = st.mode ?? 'off';
        this._mode = mode;
        if (st.color)
            this._color = safeColor(st.color);
        if (typeof st.label === 'string')
            this._pill.text = st.label;
        this._pill.set_style(`background-color: ${this._color};`);

        const s = uiScale();
        this._arrow.set_size(CANVAS * s, CANVAS * s);
        this._arrow.queue_repaint();

        let visible = false, hideSystem = false;
        if (mode === 'full') {
            visible = true;
            hideSystem = true;
            this._arrow.show();
            this._pill.set_position(Math.round(17 * s), Math.round(22 * s));
        } else if (mode === 'label') {
            visible = true;
            this._arrow.hide();
            this._pill.set_position(Math.round(14 * s), Math.round(24 * s));
        } else if (mode === 'hidden') {
            hideSystem = true;
        }
        this._setSystemCursorHidden(hideSystem);
        this._setUnredirect(!visible);
        this.actor.visible = visible;
        this._raise();
        this._sync();
    }

    _setSystemCursorHidden(hide) {
        if (hide === this._inhibited)
            return;
        if (hide) {
            this._seat.inhibit_unfocus();
            this._tracker.inhibit_cursor_visibility();
        } else {
            this._tracker.uninhibit_cursor_visibility();
            this._seat.uninhibit_unfocus();
        }
        this._inhibited = hide;
    }

    // Full-screen apps bypass the compositor; keep compositing while we draw on top.
    _setUnredirect(allowed) {
        if (!allowed && !this._unredirectOff) {
            global.compositor.disable_unredirect();
            this._unredirectOff = true;
        } else if (allowed && this._unredirectOff) {
            global.compositor.enable_unredirect();
            this._unredirectOff = false;
        }
    }

    destroy() {
        this.setState({mode: 'off'});
        this._tracker.disconnectObject(this);
        Main.layoutManager.uiGroup.disconnectObject(this);
        this.actor.destroy();
    }
}

const Indicator = GObject.registerClass(
class LinkDeskIndicator extends PanelMenu.Button {
    _init(ext) {
        super._init(0.0, 'LinkDesk');
        this._ext = ext;
        this._arrangeCmd = null;
        this._icon = new St.Icon({icon_name: 'video-joined-displays-symbolic', style_class: 'system-status-icon'});
        this.add_child(this._icon);

        this._status = new PopupMenu.PopupMenuItem('', {reactive: false});
        this.menu.addMenuItem(this._status);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._arrange = this.menu.addAction('Arrange screens…', () => this._spawnArrange());

        this._audio = new PopupMenu.PopupSubMenuMenuItem('Headphones');
        this._audioItems = {};
        for (const [key, text] of [['here', 'Plugged into this machine'],
            ['there', 'Plugged into the other machine'], ['off', 'Don\'t switch sound']]) {
            this._audioItems[key] = this._audio.menu.addAction(text, () => ext.menuAction(`headphones:${key}`));
        }
        this.menu.addMenuItem(this._audio);
        this.setStatus({stopped: true});
    }

    _spawnArrange() {
        if (!this._arrangeCmd)
            return;
        try {
            GLib.spawn_async(null, this._arrangeCmd, null, GLib.SpawnFlags.SEARCH_PATH, null);
        } catch (e) {
            logError(e, 'LinkDesk: could not open the arrange window');
        }
    }

    setStatus(st) {
        let text;
        if (!st || st.stopped || !st.me) {
            text = 'LinkDesk is not running';
        } else if (st.connected) {
            text = `Connected to ${st.peer?.name ?? 'the other machine'}`;
            if (st.focus === 'there')
                text += ' (cursor is there)';
        } else {
            text = st.peer?.name ? `Looking for ${st.peer.name}…` : 'Looking for the other machine…';
        }
        if (st?.problem)
            text += `\n${st.problem}`;
        this._status.label.text = text;
        this._icon.opacity = st?.connected ? 255 : 110;
        this._arrangeCmd = st?.arrange_cmd ?? null;
        this._arrange.visible = !!st?.me;
        this._audio.visible = !!st?.me;
        const hp = st?.headphones ?? 'off';
        for (const [key, item] of Object.entries(this._audioItems))
            item.setOrnament(key === hp ? PopupMenu.Ornament.CHECK : PopupMenu.Ornament.NONE);
        this._audioItems.there.visible = !!st?.connected || hp === 'there';
    }
});

class Service {
    constructor(ext) {
        this._ext = ext;
    }

    GetLayout() {
        const monitors = Main.layoutManager.monitors.map(m => ({
            x: m.x, y: m.y, width: m.width, height: m.height, scale: m.geometry_scale,
        }));
        return JSON.stringify({monitors});
    }

    GetPointer() {
        const [x, y, mods] = global.get_pointer();
        return [x, y, mods];
    }

    WarpPointer(x, y) {
        this._ext.seat.warp_pointer(x, y);
        this._ext.overlay._sync();
    }

    SetZones(json) {
        this._ext.setZones(JSON.parse(json));
    }

    SetCursor(json) {
        this._ext.overlay.setState(JSON.parse(json));
    }

    SetStatus(json) {
        this._ext.indicator.setStatus(JSON.parse(json));
    }
}

export default class LinkDeskExtension extends Extension {
    enable() {
        this.seat = global.stage.context.get_backend().get_default_seat();
        this.overlay = new CursorOverlay();
        this._zones = [];
        this._zoneFired = false;

        this.indicator = new Indicator(this);
        Main.panel.addToStatusArea(this.uuid, this.indicator);

        this._tracker = global.backend.get_cursor_tracker();
        this._tracker.connectObject('position-invalidated', () => this._checkZones(), this);
        Main.layoutManager.connectObject('monitors-changed',
            () => this._dbus?.emit_signal('LayoutChanged', null), this);

        this._dbus = Gio.DBusExportedObject.wrapJSObject(IFACE_XML, new Service(this));
        this._dbus.export(Gio.DBus.session, OBJ_PATH);
        this._nameId = Gio.bus_own_name_on_connection(Gio.DBus.session, BUS_NAME,
            Gio.BusNameOwnerFlags.NONE, null, null);

        // If the daemon stops or crashes, never leave the cursor hidden.
        this._daemonWatch = Gio.bus_watch_name_on_connection(Gio.DBus.session, DAEMON_BUS,
            Gio.BusNameWatcherFlags.NONE, null, () => this._daemonGone());
    }

    disable() {
        Gio.bus_unwatch_name(this._daemonWatch);
        Gio.bus_unown_name(this._nameId);
        this._dbus.unexport();
        this._dbus = null;
        this._tracker.disconnectObject(this);
        Main.layoutManager.disconnectObject(this);
        this.overlay.destroy();
        this.overlay = null;
        this.indicator.destroy();
        this.indicator = null;
        this._zones = [];
    }

    _daemonGone() {
        this._zones = [];
        this.overlay?.setState({mode: 'off'});
        this.indicator?.setStatus({stopped: true});
    }

    setZones(zones) {
        this._zones = Array.isArray(zones) ? zones : [];
        this._zoneFired = false;
    }

    menuAction(action) {
        this._dbus?.emit_signal('MenuAction', new GLib.Variant('(s)', [action]));
    }

    _checkZones() {
        if (this._zoneFired || this._zones.length === 0)
            return;
        const [x, y, mods] = global.get_pointer();
        if (mods & BUTTONS)
            return; // never carry a drag across screens
        for (const z of this._zones) {
            if (x >= z.x0 && x < z.x1 && y >= z.y0 && y < z.y1) {
                this._zoneFired = true;
                this._dbus.emit_signal('ZoneHit', new GLib.Variant('(sii)', [String(z.id), x, y]));
                return;
            }
        }
    }
}
