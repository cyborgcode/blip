// Blip helper for GNOME Shell. Installed and managed by the Blip app; not meant to be
// used on its own.
//
// On Wayland only the compositor can see the pointer everywhere, draw above every window
// and click on behalf of another mouse. This helper does exactly that for the Blip app:
//
//   * Edge watch: when your cursor hits the edge that leads to the other machine, it hides
//     your cursor and captures your mouse, touchpad and keyboard, sending them to the app.
//   * Visitor: the other machine's cursor is drawn here as a colored arrow. It moves on
//     its own; when it moves, clicks or scrolls it briefly drives the real pointer, and a
//     plain arrow marks where your own cursor is waiting.
//   * Clipboard: reports copies to the app and applies copies from the other machine.
//   * A small top-bar icon with the status and the sound switch.

import Cairo from 'cairo';
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const VERSION = 2;   // keep in sync with metadata.json and blip/helper.py
const BUS_NAME = 'io.github.cyborgcode.Blip.Shell';
const OBJ_PATH = '/io/github/cyborgcode/Blip/Shell';
const APP_BUS = 'io.github.cyborgcode.Blip';

const IFACE_XML = `<node>
  <interface name="io.github.cyborgcode.Blip.Shell">
    <method name="GetVersion"><arg type="u" name="version" direction="out"/></method>
    <method name="GetLayout"><arg type="s" name="json" direction="out"/></method>
    <method name="GetPointer">
      <arg type="i" name="x" direction="out"/>
      <arg type="i" name="y" direction="out"/>
    </method>
    <method name="SetZones"><arg type="s" name="json" direction="in"/></method>
    <method name="SetStatus"><arg type="s" name="json" direction="in"/></method>
    <method name="Capture">
      <arg type="b" name="on" direction="in"/>
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="VisitorEnter"><arg type="s" name="json" direction="in"/></method>
    <method name="VisitorEvents"><arg type="a(uidd)" name="events" direction="in"/></method>
    <method name="VisitorLeave"/>
    <method name="SetClipboard">
      <arg type="s" name="mime" direction="in"/>
      <arg type="ay" name="data" direction="in"/>
    </method>
    <signal name="ZoneHit"><arg type="i" name="x"/><arg type="i" name="y"/></signal>
    <signal name="VisitorZoneHit"><arg type="i" name="x"/><arg type="i" name="y"/></signal>
    <signal name="LocalEvents"><arg type="a(uidd)" name="events"/></signal>
    <signal name="Action"><arg type="s" name="name"/></signal>
    <signal name="LayoutChanged"/>
    <signal name="ClipboardChanged"><arg type="s" name="mime"/><arg type="ay" name="data"/></signal>
  </interface>
</node>`;

// Input events exchanged with the app, as (type, code, a, b):
const EV_MOTION = 1;     // a, b = dx, dy in logical pixels (after the sender's acceleration)
const EV_BUTTON = 2;     // code = Clutter button number, a = 1 pressed / 0 released
const EV_SCROLL = 3;     // code = source | finish_flags << 8, a, b = smooth dx, dy
const EV_DISCRETE = 4;   // code = direction | source << 8
const EV_KEY = 5;        // code = evdev key code, a = 1 pressed / 0 released

const KEY_ESC = 1;
const CTRL = [29, 97], ALT = [56, 100], SHIFT = [42, 54];
const BUTTON_MASK = Clutter.ModifierType.BUTTON1_MASK | Clutter.ModifierType.BUTTON2_MASK |
    Clutter.ModifierType.BUTTON3_MASK;
const MAX_CLIP = 16 * 1024 * 1024;
const NAME_DELAY = 700, NAME_SHOW = 1500, FADE_AFTER = 3000;

// Pointer shapes, tip at (0, 0), drawn PAD px inside a CANVAS-sized square.
const PAD = 3;
const CANVAS = 34;
const KITE = [[0, 0], [24.5, 9.5], [13.2, 13.2], [9.5, 24.5]];
const ARROW = [[0, 0], [0, 17], [4.2, 13.2], [7, 19.6], [10, 18.3], [7.2, 12], [12.6, 12]];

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

// The app always works in logical pixels. On HiDPI screens in GNOME's "physical" layout
// mode the stage counts device pixels (scale factor 2 or 3); convert at the D-Bus edge.
// With fractional scaling (the usual "logical" mode) the factor is 1 and nothing changes.
function toApp(v) {
    return v / uiScale();
}

function toStage(v) {
    return v * uiScale();
}

// The visitor and the waiting arrow follow the cursor size picked in Settings ›
// Accessibility, like the real cursor does.
let cursorSize = 24;

function spriteScale() {
    return uiScale() * Math.max(cursorSize, 16) / 24;
}

function nowUs() {
    return GLib.get_monotonic_time();
}

function monitorAt(x, y) {
    return Main.layoutManager.monitors.find(m =>
        x >= m.x && x < m.x + m.width && y >= m.y && y < m.y + m.height);
}

// Keep a point on screen. Points in a gap between monitors are pulled back into the
// monitor the cursor came from, like a real pointer.
function clampToScreens(x, y, fromX, fromY) {
    if (monitorAt(x, y))
        return [x, y];
    const m = monitorAt(fromX, fromY) ?? Main.layoutManager.primaryMonitor ?? Main.layoutManager.monitors[0];
    if (!m)
        return [x, y];
    return [Math.min(Math.max(x, m.x), m.x + m.width - 1), Math.min(Math.max(y, m.y), m.y + m.height - 1)];
}

class CursorSprite {
    // kind: 'visitor' = colored kite with a name tag, 'ghost' = a plain arrow showing where
    // your own cursor waits while the visitor drives the pointer.
    constructor(kind) {
        this._kind = kind;
        this._color = '#2f7de1';
        this.actor = new St.Widget({reactive: false, can_focus: false, visible: false});
        this._area = new St.DrawingArea({reactive: false});
        this._area.connect('repaint', area => this._paint(area));
        this.actor.add_child(this._area);
        this.pill = null;
        if (kind === 'visitor') {
            this.pill = new St.Label({style_class: 'blip-pill', reactive: false, text: '', opacity: 0});
            this.actor.add_child(this.pill);
        }
        Main.layoutManager.uiGroup.add_child(this.actor);
        this.relayout();
    }

    relayout() {
        const s = spriteScale();
        this._area.set_size(Math.ceil(CANVAS * s), Math.ceil(CANVAS * s));
        this.pill?.set_position(Math.round(20 * s), Math.round(25 * s));
        this._area.queue_repaint();
    }

    setColor(c) {
        this._color = safeColor(c);
        this.pill?.set_style(`background-color: ${this._color};`);
        this._area.queue_repaint();
    }

    setName(text) {
        if (this.pill)
            this.pill.text = text ?? '';
    }

    moveTo(x, y) {
        const s = spriteScale();
        this.actor.set_position(Math.round(x - PAD * s), Math.round(y - PAD * s));
    }

    raise() {
        const parent = this.actor.get_parent();
        if (parent && parent.get_last_child() !== this.actor)
            parent.set_child_above_sibling(this.actor, null);
    }

    _paint(area) {
        const cr = area.get_context();
        const s = spriteScale();
        const shape = this._kind === 'visitor' ? KITE : ARROW;
        const path = () => {
            cr.moveTo(shape[0][0], shape[0][1]);
            for (let i = 1; i < shape.length; i++)
                cr.lineTo(shape[i][0], shape[i][1]);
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
        if (this._kind === 'visitor') {
            const [r, g, b] = rgb(this._color);
            cr.setSourceRGBA(r, g, b, 1);
        } else {
            cr.setSourceRGBA(0.08, 0.08, 0.08, 1);
        }
        cr.fillPreserve();
        cr.setLineWidth(1.6);
        cr.setSourceRGBA(1, 1, 1, 0.95);
        cr.stroke();
        cr.$dispose();
    }

    destroy() {
        this.actor.destroy();
    }
}

// The other machine's cursor on this screen.
class Visitor {
    constructor(helper) {
        this._h = helper;
        this.sprite = new CursorSprite('visitor');
        this.ghost = new CursorSprite('ghost');
        this.active = false;
        this.x = 0;
        this.y = 0;
        this.owner = 'local';        // who drives the real pointer right now
        this.local = [0, 0];         // where your own cursor waits while the visitor drives
        this.buttons = new Set();
        this.keys = new Set();
        this._recent = [];           // pointer positions we asked for, to tell them from your mouse
        this._timers = {};
        this._leaving = false;
        this._waiting = [];          // visitor clicks/keys held back while you drag
    }

    enter(info) {
        // Set up the virtual mouse and keyboard now, so the first click or key isn't lost
        // while apps learn about them.
        this._h.vpointer();
        this._h.vkeyboard();
        this.sprite.setColor(info.color);
        this.sprite.setName(info.name);
        const ix = toStage(Number(info.x) || 0), iy = toStage(Number(info.y) || 0);
        const [x, y] = clampToScreens(ix, iy, ix, iy);
        this.x = x;
        this.y = y;
        this.active = true;
        this._leaving = false;
        this.sprite.moveTo(x, y);
        this.sprite.actor.opacity = 255;
        this.sprite.actor.show();
        this.sprite.raise();
        this._showName();
        this._armFade();
        this._h.syncUnredirect();
    }

    leave() {
        if (!this.active)
            return;
        const t = nowUs();
        for (const code of this.keys)
            this._h.injectKey(code, false);
        this.keys.clear();
        if (this.buttons.size > 0) {
            this._h.vpointer().notify_absolute_motion(t, this.x, this.y);
            for (const b of this.buttons)
                this._h.vpointer().notify_button(t, b, Clutter.ButtonState.RELEASED);
            this.buttons.clear();
        }
        this.active = false;
        this._waiting = [];
        this._clearTimers();
        this.sprite.actor.hide();
        this.sprite.pill.opacity = 0;
        if (this.owner === 'visitor')
            this._giveBack(this.local[0], this.local[1]);
        this._h.syncUnredirect();
    }

    events(list) {
        if (!this.active)
            return;
        for (const ev of list) {
            const [type, code, a, b] = ev;
            if (type === EV_MOTION)
                this._move(toStage(a), toStage(b));
            else if (this._waiting.length > 0 || this._youAreDragging())
                this._hold(ev);
            else if (type === EV_BUTTON)
                this._button(code, a > 0.5);
            else if (type === EV_SCROLL)
                this._scroll(code & 0xff, code >> 8, a, b);
            else if (type === EV_DISCRETE)
                this._discrete(code & 0xff, code >> 8);
            else if (type === EV_KEY)
                this._key(code, a > 0.5);
        }
    }

    // --- the visitor drives the real pointer --------------------------------
    _take() {
        if (this.owner === 'visitor')
            return;
        const [pt] = this._h.tracker.get_pointer();
        this.local = [pt.x, pt.y];
        this._remember(pt.x, pt.y);
        this.owner = 'visitor';
        this._h.setSystemCursorHidden('visitor', true);
        if (!this._h.captureActive()) {
            this.ghost.moveTo(pt.x, pt.y);
            this.ghost.actor.show();
            this.ghost.raise();
        }
        this.sprite.raise();
        this._h.syncUnredirect();
    }

    _giveBack(x, y) {
        this.owner = 'local';
        this._recent = [];
        if (this._h.captureActive())
            this._h.recenterCapture();   // your cursor is away: the pointer goes back to capturing
        else
            this._h.seat.warp_pointer(Math.round(x), Math.round(y));
        this.ghost.actor.hide();
        this._h.setSystemCursorHidden('visitor', false);
        this._h.syncUnredirect();
    }

    // Your own cursor came home while the visitor was driving the pointer.
    handBack(x, y) {
        if (this.buttons.size > 0) {
            this.local = [x, y];
            this.ghost.moveTo(x, y);
            this.ghost.actor.show();
            this.ghost.raise();
            this.sprite.raise();
            return;
        }
        this._giveBack(x, y);
    }

    _point() {
        this._h.vpointer().notify_absolute_motion(nowUs(), this.x, this.y);
        this._remember(this.x, this.y);
    }

    _remember(x, y) {
        const t = Date.now();
        this._recent = this._recent.filter(p => t - p[2] < 400);
        this._recent.push([x, y, t]);
        if (this._recent.length > 24)
            this._recent.shift();
    }

    // Called whenever the real pointer moved. Returns true if the visitor handled it.
    onRealPointer(x, y) {
        if (!this.active || this.owner !== 'visitor')
            return false;
        let best = null, bestD = Infinity;
        for (const p of this._recent) {
            const d = Math.hypot(p[0] - x, p[1] - y);
            if (d < bestD) {
                bestD = d;
                best = p;
            }
        }
        if (best && bestD < 0.75)
            return true;    // a position we asked for (or one from just before)
        const base = best ?? [this.x, this.y];
        const dx = x - base[0], dy = y - base[1];
        const [lx, ly] = clampToScreens(this.local[0] + dx, this.local[1] + dy, this.local[0], this.local[1]);
        if (this.buttons.size > 0) {
            // The visitor is dragging: your cursor moves on its own, the drag stays put.
            this.local = [lx, ly];
            this.ghost.moveTo(lx, ly);
            this._point();
            return true;
        }
        // Your own mouse moved: it takes the pointer back, continuing from where it waited.
        this._giveBack(lx, ly);
        return true;
    }

    // You are dragging something with your own mouse here: the visitor still moves, but
    // doesn't take the pointer, and its clicks and keys wait until you let go.
    _youAreDragging() {
        if (this.owner !== 'local' || this._h.captureActive())
            return false;
        const [, , mods] = global.get_pointer();
        return (mods & BUTTON_MASK) !== 0;
    }

    _hold(ev) {
        this._waiting.push(ev);
        if (this._timers.waiting)
            return;
        this._timers.waiting = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 40, () => {
            if (this._youAreDragging())
                return GLib.SOURCE_CONTINUE;
            delete this._timers.waiting;
            const list = this._waiting;
            this._waiting = [];
            this.events(list);
            return GLib.SOURCE_REMOVE;
        });
    }

    _move(dx, dy) {
        const [nx, ny] = clampToScreens(this.x + dx, this.y + dy, this.x, this.y);
        this.x = nx;
        this.y = ny;
        this.sprite.moveTo(nx, ny);
        this._wake();
        if (!this._youAreDragging()) {
            this._take();
            this._point();
        }
        if (this.buttons.size === 0 && !this._leaving && this._h.zoneAt(nx, ny)) {
            this._leaving = true;
            this._h.emit('VisitorZoneHit', '(ii)', [Math.round(toApp(nx)), Math.round(toApp(ny))]);
        }
    }

    _button(button, pressed) {
        if (pressed === this.buttons.has(button))
            return;
        this._take();
        this._point();
        if (pressed)
            this.buttons.add(button);
        else
            this.buttons.delete(button);
        this._h.beforeVisitorInput();
        this._h.vpointer().notify_button(nowUs(), button,
            pressed ? Clutter.ButtonState.PRESSED : Clutter.ButtonState.RELEASED);
        this._wake();
    }

    _scroll(source, finish, dx, dy) {
        this._take();
        this._point();
        this._h.beforeVisitorInput();
        this._h.vpointer().notify_scroll_continuous(nowUs(), dx * 10, dy * 10, source, finish);
        this._wake();
    }

    _discrete(direction, source) {
        this._take();
        this._point();
        this._h.beforeVisitorInput();
        this._h.vpointer().notify_discrete_scroll(nowUs(), direction, source);
        this._wake();
    }

    _key(code, pressed) {
        if (pressed === this.keys.has(code))
            return;
        if (pressed)
            this.keys.add(code);
        else
            this.keys.delete(code);
        this._h.beforeVisitorInput();
        this._h.injectKey(code, pressed);
    }

    // --- looks: name tag on arrival and when it stops, fade when idle --------
    _wake() {
        this.sprite.actor.remove_all_transitions();
        this.sprite.actor.opacity = 255;
        this._clearTimer('stop');
        this._timers.stop = GLib.timeout_add(GLib.PRIORITY_DEFAULT, NAME_DELAY, () => {
            delete this._timers.stop;
            this._showName();
            return GLib.SOURCE_REMOVE;
        });
        this._armFade();
    }

    _showName() {
        const pill = this.sprite.pill;
        pill.remove_all_transitions();
        pill.ease({opacity: 255, duration: 120, mode: Clutter.AnimationMode.EASE_OUT_QUAD});
        this._clearTimer('name');
        this._timers.name = GLib.timeout_add(GLib.PRIORITY_DEFAULT, NAME_SHOW, () => {
            delete this._timers.name;
            pill.ease({opacity: 0, duration: 250, mode: Clutter.AnimationMode.EASE_OUT_QUAD});
            return GLib.SOURCE_REMOVE;
        });
    }

    _armFade() {
        this._clearTimer('fade');
        this._timers.fade = GLib.timeout_add(GLib.PRIORITY_DEFAULT, FADE_AFTER, () => {
            delete this._timers.fade;
            if (this.buttons.size === 0)
                this.sprite.actor.ease({opacity: 0, duration: 400, mode: Clutter.AnimationMode.EASE_OUT_QUAD});
            return GLib.SOURCE_REMOVE;
        });
    }

    _clearTimer(name) {
        if (this._timers[name]) {
            GLib.source_remove(this._timers[name]);
            delete this._timers[name];
        }
    }

    _clearTimers() {
        for (const name of Object.keys(this._timers))
            this._clearTimer(name);
    }

    relayout() {
        this.sprite.relayout();
        this.ghost.relayout();
    }

    raise() {
        if (this.ghost.actor.visible)
            this.ghost.raise();
        if (this.sprite.actor.visible)
            this.sprite.raise();
    }

    visible() {
        return this.active || this.ghost.actor.visible;
    }

    destroy() {
        this.leave();
        this._clearTimers();
        this.sprite.destroy();
        this.ghost.destroy();
    }
}

// Your cursor is on the other machine: hide it and capture this machine's input.
class Capture {
    constructor(helper) {
        this._h = helper;
        this.active = false;
        this._queue = [];
        this._flushId = 0;
    }

    start() {
        if (this.active)
            return true;
        const h = this._h;
        const [pt] = h.tracker.get_pointer();
        this._saved = [pt.x, pt.y];
        this._actor = new St.Widget({
            reactive: true, can_focus: true, x: 0, y: 0,
            width: global.stage.width, height: global.stage.height,
        });
        Main.layoutManager.uiGroup.add_child(this._actor);
        const grab = Main.pushModal(this._actor, {actionMode: Shell.ActionMode.NONE});
        // GNOME 46-49 can refuse the keyboard (another app holds it); GNOME 50 grabs always succeed.
        const refused = grab.get_seat_state
            ? (grab.get_seat_state() & Clutter.GrabState.KEYBOARD) === 0
            : grab.is_revoked?.() ?? false;
        if (refused) {
            Main.popModal(grab);
            this._actor.destroy();
            this._actor = null;
            return false;
        }
        this._grab = grab;
        this._actor.connect('captured-event', (actor, event) => this._onEvent(event));
        this.active = true;
        this._keys = new Set();
        h.setSystemCursorHidden('capture', true);
        const m = Main.layoutManager.primaryMonitor ?? Main.layoutManager.monitors[0];
        this._box = [m.x + m.width / 4, m.y + m.height / 4, m.x + m.width * 3 / 4, m.y + m.height * 3 / 4];
        this._center = [Math.round(m.x + m.width / 2), Math.round(m.y + m.height / 2)];
        this._last = [pt.x, pt.y];
        this._recenter();
        return true;
    }

    stop(x, y) {
        if (!this.active)
            return;
        this.active = false;
        this._queue = [];
        if (this._flushId) {
            GLib.source_remove(this._flushId);
            this._flushId = 0;
        }
        if (this._grab) {
            Main.popModal(this._grab);
            this._grab = null;
        }
        if (this._resumeId) {
            GLib.source_remove(this._resumeId);
            this._resumeId = 0;
        }
        this._actor?.destroy();
        this._actor = null;
        const [tx, ty] = x >= 0 && y >= 0 ? [x, y] : this._saved;
        if (this._h.visitorDrivesPointer())
            this._h.visitor.handBack(tx, ty);
        else
            this._h.seat.warp_pointer(Math.round(tx), Math.round(ty));
        this._h.setSystemCursorHidden('capture', false);
    }

    // While the visitor needs the pointer here too (both cursors swapped), let its
    // clicks and scrolls through for a moment.
    suspendFor(ms) {
        if (!this.active)
            return;
        if (this._grab) {
            Main.popModal(this._grab);
            this._grab = null;
            this._actor.hide();     // or it would catch the visitor's click itself
            // Keys you hold now would be released while the grab is lifted and never
            // reach the other computer: release them there now.
            for (const code of this._keys)
                this._push([EV_KEY, code, 0, 0]);
            this._keys.clear();
        }
        if (this._resumeId)
            GLib.source_remove(this._resumeId);
        this._resumeId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
            this._resumeId = 0;
            if (this.active && !this._grab && !this._h.visitorHoldsInput()) {
                this._actor.show();
                this._grab = Main.pushModal(this._actor, {actionMode: Shell.ActionMode.NONE});
            }
            else if (this.active && !this._grab)
                this.suspendFor(ms);
            return GLib.SOURCE_REMOVE;
        });
    }

    _inBox(x, y) {
        const b = this._box;
        return x >= b[0] && x <= b[2] && y >= b[1] && y <= b[3];
    }

    recenter() {
        this._recenter();
    }

    _recenter() {
        if (this._h.visitorDrivesPointer())
            return;
        this._warpPending = true;
        this._h.seat.warp_pointer(this._center[0], this._center[1]);
    }

    // Your mouse's movement is read from the pointer position: it moves the (hidden)
    // pointer, we take the difference and put it back in the middle when it strays.
    // (Relative motion from Clutter events can't be read from JavaScript on GNOME 50.)
    onPosition(x, y) {
        if (!this.active || this._h.visitorDrivesPointer())
            return;
        if (this._warpPending && this._inBox(x, y)) {
            this._warpPending = false;
            this._last = [...this._center];
        }
        const dx = x - this._last[0], dy = y - this._last[1];
        this._last = [x, y];
        if (dx !== 0 || dy !== 0)
            this._push([EV_MOTION, 0, toApp(dx), toApp(dy)]);
        if (!this._inBox(x, y))
            this._recenter();
    }

    _onEvent(event) {
        if (!this._grab)
            return Clutter.EVENT_PROPAGATE;
        const T = Clutter.EventType;
        switch (event.type()) {
        case T.MOTION:
            break;      // followed through the pointer position, see onPosition()
        case T.BUTTON_PRESS:
        case T.BUTTON_RELEASE:
            this._push([EV_BUTTON, event.get_button(), event.type() === T.BUTTON_PRESS ? 1 : 0, 0]);
            break;
        case T.SCROLL: {
            if (event.get_flags() & Clutter.EventFlags.FLAG_POINTER_EMULATED)
                break;
            const dir = event.get_scroll_direction();
            const source = event.get_scroll_source();
            if (dir === Clutter.ScrollDirection.SMOOTH) {
                const [dx, dy] = event.get_scroll_delta();
                this._push([EV_SCROLL, source | (event.get_scroll_finish_flags() << 8), dx, dy]);
            } else {
                this._push([EV_DISCRETE, dir | (source << 8), 0, 0]);
            }
            break;
        }
        case T.KEY_PRESS:
        case T.KEY_RELEASE: {
            const code = event.get_key_code() - 8;
            const pressed = event.type() === T.KEY_PRESS;
            if (pressed && (event.get_flags() & Clutter.EventFlags.FLAG_REPEATED))
                break;
            if (pressed)
                this._keys.add(code);
            else
                this._keys.delete(code);
            const held = list => list.some(k => this._keys.has(k));
            if (pressed && code === KEY_ESC && held(CTRL) && held(ALT) && held(SHIFT)) {
                this._h.emit('Action', '(s)', ['home']);
                break;
            }
            this._push([EV_KEY, code, pressed ? 1 : 0, 0]);
            break;
        }
        default:
            break;
        }
        return Clutter.EVENT_STOP;
    }

    _push(ev) {
        const last = this._queue[this._queue.length - 1];
        if (ev[0] === EV_MOTION && last && last[0] === EV_MOTION) {
            last[2] += ev[2];
            last[3] += ev[3];
        } else {
            this._queue.push(ev);
        }
        if (!this._flushId) {
            this._flushId = GLib.idle_add(GLib.PRIORITY_HIGH, () => {
                this._flushId = 0;
                const batch = this._queue;
                this._queue = [];
                if (batch.length && this.active)
                    this._h.emit('LocalEvents', '(a(uidd))', [batch]);
                return GLib.SOURCE_REMOVE;
            });
        }
    }

    destroy() {
        this.stop(-1, -1);
    }
}

const Indicator = GObject.registerClass(
class BlipIndicator extends PanelMenu.Button {
    _init(helper) {
        super._init(0.0, 'Blip');
        this._h = helper;
        const gicon = Gio.FileIcon.new(Gio.File.new_for_path(`${helper.path}/icons/blip-symbolic.svg`));
        this._icon = new St.Icon({gicon, style_class: 'system-status-icon'});
        this.add_child(this._icon);

        this._status = new PopupMenu.PopupMenuItem('', {reactive: false});
        this.menu.addMenuItem(this._status);

        this._soundSection = new PopupMenu.PopupMenuSection();
        this._soundSep = new PopupMenu.PopupSeparatorMenuItem('Sound in the headphones');
        this.menu.addMenuItem(this._soundSep);
        this.menu.addMenuItem(this._soundSection);

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this.menu.addAction('Open Blip', () => helper.emit('Action', '(s)', ['open']));
        this.setStatus(null);
    }

    setStatus(st) {
        this.visible = !!st?.running;
        if (!st?.running)
            return;
        let text;
        if (!st.paired)
            text = 'Not paired yet';
        else if (st.connected)
            text = `Connected to ${st.peer?.name ?? 'the other computer'}`;
        else
            text = st.peer?.name ? `Looking for ${st.peer.name}…` : 'Looking for the other computer…';
        if (st.visitor && st.peer?.name)
            text += `\n${st.peer.name}'s cursor is on this screen`;
        this._status.label.text = text;
        this._icon.opacity = st.connected ? 255 : 120;

        this._soundSection.removeAll();
        const canListen = st.connected && st.headphones && st.peer;
        this._soundSep.visible = !!canListen;
        if (canListen) {
            for (const who of [st.me, st.peer]) {
                const item = this._soundSection.addAction(`Hear ${who.name}`,
                    () => this._h.emit('Action', '(s)', [`listen:${who.id}`]));
                item.setOrnament(st.listen === who.id ? PopupMenu.Ornament.CHECK : PopupMenu.Ornament.NONE);
            }
        }
    }
});

class Service {
    constructor(helper) {
        this._h = helper;
    }

    GetVersion() {
        return VERSION;
    }

    GetLayout() {
        const lm = Main.layoutManager;
        const monitors = lm.monitors.map(m => ({
            x: toApp(m.x), y: toApp(m.y), width: toApp(m.width), height: toApp(m.height),
            scale: m.geometry_scale,
        }));
        return JSON.stringify({monitors, primary: lm.primaryIndex});
    }

    GetPointer() {
        const [x, y] = global.get_pointer();
        return [Math.round(toApp(x)), Math.round(toApp(y))];
    }

    SetZones(json) {
        this._h.setZones(JSON.parse(json));
    }

    SetStatus(json) {
        this._h.setStatus(JSON.parse(json));
    }

    Capture(on, x, y) {
        return this._h.capture(on, x >= 0 ? toStage(x) : x, y >= 0 ? toStage(y) : y);
    }

    VisitorEnter(json) {
        this._h.visitor.enter(JSON.parse(json));
    }

    VisitorEvents(events) {
        this._h.visitor.events(events);
    }

    VisitorLeave() {
        this._h.visitor.leave();
    }

    SetClipboard(mime, data) {
        this._h.setClipboard(mime, data);
    }
}

export default class BlipHelper extends Extension {
    enable() {
        this.seat = global.stage.context.get_backend().get_default_seat();
        this.tracker = global.backend.get_cursor_tracker();
        this._hidden = new Set();
        this._unredirectOff = false;
        this._zones = [];
        this._zoneFired = false;
        this._status = null;
        this._vpointer = null;
        this._vkeyboard = null;

        this.visitor = new Visitor(this);
        this._capture = new Capture(this);
        this._indicator = new Indicator(this);
        Main.panel.addToStatusArea(this.uuid, this._indicator);

        this.tracker.connectObject('position-invalidated', () => this._onPointerMoved(), this);
        Main.layoutManager.connectObject('monitors-changed', () => {
            this.visitor.relayout();
            this.emit('LayoutChanged', null, null);
        }, this);
        Main.layoutManager.uiGroup.connectObject('child-added', () => this.visitor.raise(), this);

        this._selection = global.display.get_selection();
        this._ourSource = null;
        this._selection.connectObject('owner-changed', (sel, type, source) => this._onClipboard(type, source), this);

        this._interface = new Gio.Settings({schema_id: 'org.gnome.desktop.interface'});
        const readCursorSize = () => {
            cursorSize = this._interface.get_int('cursor-size') || 24;
            this.visitor.relayout();
        };
        this._interface.connectObject('changed::cursor-size', readCursorSize, this);
        readCursorSize();
        this._magPaused = false;

        this._settings = this.getSettings();
        Main.wm.addKeybinding('toggle-listen', this._settings, Meta.KeyBindingFlags.IGNORE_AUTOREPEAT,
            Shell.ActionMode.NORMAL | Shell.ActionMode.OVERVIEW,
            () => this.emit('Action', '(s)', ['listen-toggle']));

        this._dbus = Gio.DBusExportedObject.wrapJSObject(IFACE_XML, new Service(this));
        this._dbus.export(Gio.DBus.session, OBJ_PATH);
        this._nameId = Gio.bus_own_name_on_connection(Gio.DBus.session, BUS_NAME,
            Gio.BusNameOwnerFlags.NONE, null, null);
        // If the app stops or crashes, never leave the cursor hidden or captured.
        this._appWatch = Gio.bus_watch_name_on_connection(Gio.DBus.session, APP_BUS,
            Gio.BusNameWatcherFlags.NONE, null, () => this._appGone());
    }

    disable() {
        Gio.bus_unwatch_name(this._appWatch);
        Gio.bus_unown_name(this._nameId);
        this._dbus.unexport();
        this._dbus = null;
        Main.wm.removeKeybinding('toggle-listen');
        this._settings = null;
        this._selection.disconnectObject(this);
        this.tracker.disconnectObject(this);
        Main.layoutManager.disconnectObject(this);
        Main.layoutManager.uiGroup.disconnectObject(this);
        this._capture.destroy();
        this._capture = null;
        this.visitor.destroy();
        this.visitor = null;
        for (const reason of [...this._hidden])
            this.setSystemCursorHidden(reason, false);
        this._setUnredirect(true);
        this._interface.disconnectObject(this);
        this._interface = null;
        this._syncMagnifier();
        this._indicator.destroy();
        this._indicator = null;
        this._vpointer = null;
        this._vkeyboard = null;
        this._zones = [];
    }

    emit(name, sig, args) {
        this._dbus?.emit_signal(name, sig ? new GLib.Variant(sig, args) : null);
    }

    // --- shared pieces ---------------------------------------------------------
    vpointer() {
        if (!this._vpointer)
            this._vpointer = this.seat.create_virtual_device(Clutter.InputDeviceType.POINTER_DEVICE);
        return this._vpointer;
    }

    vkeyboard() {
        if (!this._vkeyboard)
            this._vkeyboard = this.seat.create_virtual_device(Clutter.InputDeviceType.KEYBOARD_DEVICE);
        return this._vkeyboard;
    }

    injectKey(code, pressed) {
        this.vkeyboard().notify_key(nowUs(), code, pressed ? Clutter.KeyState.PRESSED : Clutter.KeyState.RELEASED);
    }

    // When both cursors are swapped, this machine captures its own input while the
    // visitor clicks or types here: lift the grab for a moment so that input lands.
    beforeVisitorInput() {
        if (this._capture?.active)
            this._capture.suspendFor(250);
    }

    visitorHoldsInput() {
        return this.visitor?.buttons.size > 0 || this.visitor?.keys.size > 0;
    }

    captureActive() {
        return !!this._capture?.active;
    }

    recenterCapture() {
        this._capture?.recenter();
    }

    visitorDrivesPointer() {
        return !!this.visitor?.active && this.visitor.owner === 'visitor';
    }

    setSystemCursorHidden(reason, hide) {
        const before = this._hidden.size > 0;
        if (hide)
            this._hidden.add(reason);
        else
            this._hidden.delete(reason);
        const after = this._hidden.size > 0;
        if (before !== after && after) {
            this.seat.inhibit_unfocus();
            this.tracker.inhibit_cursor_visibility();
        } else if (before !== after) {
            this.tracker.uninhibit_cursor_visibility();
            this.seat.uninhibit_unfocus();
        }
        this._syncMagnifier();
    }

    // Zoom (Settings › Accessibility) draws its own copy of the cursor and follows the
    // pointer. Hide that copy whenever we hide the cursor, and while your cursor is on
    // the other computer keep the zoomed view where you left it.
    _syncMagnifier() {
        const mag = Main.magnifier;
        if (!mag)
            return;
        if (mag._mouseSprite)
            mag._mouseSprite.opacity = this._hidden?.size > 0 ? 0 : 255;
        const away = !!this._capture?.active;
        if (away && !this._magPaused && mag.isActive?.() && mag.isTrackingMouse?.()) {
            mag.stopTrackingMouse();
            this._magPaused = true;
        } else if (!away && this._magPaused) {
            this._magPaused = false;
            if (mag.isActive?.())
                mag.startTrackingMouse();
        }
    }

    // Full-screen apps bypass the compositor; keep compositing while we draw on top.
    syncUnredirect() {
        this._setUnredirect(!this.visitor?.visible());
    }

    _setUnredirect(allowed) {
        if (!allowed && !this._unredirectOff) {
            global.compositor.disable_unredirect();
            this._unredirectOff = true;
        } else if (allowed && this._unredirectOff) {
            global.compositor.enable_unredirect();
            this._unredirectOff = false;
        }
    }

    // --- your own cursor and the edge ---------------------------------------------
    setZones(zones) {
        this._zones = (Array.isArray(zones) ? zones : []).map(z => ({
            x0: toStage(z.x0), y0: toStage(z.y0), x1: toStage(z.x1), y1: toStage(z.y1),
        }));
        this._zoneFired = false;
    }

    zoneAt(x, y) {
        return this._zones.find(z => x >= z.x0 && x < z.x1 && y >= z.y0 && y < z.y1);
    }

    _onPointerMoved() {
        const [pt, mods] = this.tracker.get_pointer();
        if (this._capture.active) {
            this._capture.onPosition(pt.x, pt.y);
            return;
        }
        if (this.visitor.onRealPointer(pt.x, pt.y))
            return;
        if (this._zoneFired || this._zones.length === 0 || (mods & BUTTON_MASK))
            return;   // never carry a drag across screens
        if (this.zoneAt(pt.x, pt.y)) {
            this._zoneFired = true;
            if (this._capture.start())
                this.emit('ZoneHit', '(ii)', [Math.round(toApp(pt.x)), Math.round(toApp(pt.y))]);
            else
                this._zoneFired = false;
        }
    }

    capture(on, x, y) {
        if (on)
            return this._capture.start();
        this._capture.stop(x, y);
        this._zoneFired = false;
        return true;
    }

    setStatus(st) {
        this._status = st;
        this._indicator?.setStatus(st);
    }

    _appGone() {
        this._zones = [];
        this._capture?.stop(-1, -1);
        this.visitor?.leave();
        this.setStatus(null);
    }

    // --- clipboard ---------------------------------------------------------------
    _onClipboard(type, source) {
        if (type !== Meta.SelectionType.SELECTION_CLIPBOARD || !source || source === this._ourSource)
            return;
        if (!this._status?.clipboard || !this._status?.connected)
            return;
        const mimes = source.get_mimetypes();
        if (mimes.some(m => m.startsWith('x-kde-passwordManagerHint')))
            return;    // password managers mark secrets this way: never send them
        let mime = null;
        if (mimes.includes('image/png'))
            mime = 'image/png';
        else
            mime = ['text/plain;charset=utf-8', 'UTF8_STRING', 'text/plain'].find(m => mimes.includes(m)) ?? null;
        if (!mime)
            return;
        const out = Gio.MemoryOutputStream.new_resizable();
        this._selection.transfer_async(type, mime, -1, out, null, (sel, res) => {
            try {
                sel.transfer_finish(res);
                out.close(null);
            } catch (e) {
                return;
            }
            const bytes = out.steal_as_bytes();
            if (bytes.get_size() === 0 || bytes.get_size() > MAX_CLIP)
                return;
            const send = mime === 'image/png' ? mime : 'text/plain;charset=utf-8';
            this.emit('ClipboardChanged', '(say)', [send, bytes.toArray()]);
        });
    }

    setClipboard(mime, data) {
        const source = Meta.SelectionSourceMemory.new(mime, new GLib.Bytes(data));
        this._ourSource = source;
        this._selection.set_owner(Meta.SelectionType.SELECTION_CLIPBOARD, source);
    }
}
