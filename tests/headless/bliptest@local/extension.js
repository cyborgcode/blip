// Test-only driver loaded into a private headless GNOME Shell: plays the part of this
// computer's own mouse and keyboard, takes screenshots and reads the helper's state.
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const HELPER = 'blip-helper@cyborgcode.github.io';
const XML = `<node><interface name="io.bliptest">
  <method name="Shot"><arg type="s" name="path" direction="in"/></method>
  <method name="Eval"><arg type="s" name="code" direction="in"/><arg type="s" name="json" direction="out"/></method>
  <method name="GetClip"><arg type="s" name="mime" direction="in"/><arg type="ay" name="data" direction="out"/></method>
</interface></node>`;

export default class TestDriver extends Extension {
    enable() {
        this._seat = global.stage.context.get_backend().get_default_seat();
        // A headless shell has no mouse or keyboard at all; a real computer does.
        this._pointer = this._seat.create_virtual_device(Clutter.InputDeviceType.POINTER_DEVICE);
        this._keyboard = this._seat.create_virtual_device(Clutter.InputDeviceType.KEYBOARD_DEVICE);
        this._dbus = Gio.DBusExportedObject.wrapJSObject(XML, this);
        this._dbus.export(Gio.DBus.session, '/io/bliptest');
        this._name = Gio.bus_own_name_on_connection(Gio.DBus.session, 'io.bliptest', 0, null, null);
    }

    disable() {
        this._dbus.unexport();
        Gio.bus_unown_name(this._name);
        this._pointer = this._keyboard = null;
    }

    // --- this computer's "own" mouse and keyboard ---
    move(dx, dy) {
        this._pointer ??= this._seat.create_virtual_device(Clutter.InputDeviceType.POINTER_DEVICE);
        this._pointer.notify_relative_motion(GLib.get_monotonic_time(), dx, dy);
    }

    button(b, pressed) {
        this._pointer ??= this._seat.create_virtual_device(Clutter.InputDeviceType.POINTER_DEVICE);
        this._pointer.notify_button(GLib.get_monotonic_time(), b,
            pressed ? Clutter.ButtonState.PRESSED : Clutter.ButtonState.RELEASED);
    }

    key(code, pressed) {
        this._keyboard ??= this._seat.create_virtual_device(Clutter.InputDeviceType.KEYBOARD_DEVICE);
        this._keyboard.notify_key(GLib.get_monotonic_time(), code,
            pressed ? Clutter.KeyState.PRESSED : Clutter.KeyState.RELEASED);
    }

    warp(x, y) {
        this._seat.warp_pointer(x, y);
    }

    setClip(mime, text) {
        const source = Meta.SelectionSourceMemory.new(mime, new GLib.Bytes(new TextEncoder().encode(text)));
        global.display.get_selection().set_owner(Meta.SelectionType.SELECTION_CLIPBOARD, source);
    }

    // --- what the helper is doing ---
    state() {
        const H = Main.extensionManager.lookup(HELPER)?.stateObj;
        if (!H?.visitor)
            return null;
        const v = H.visitor;
        const [px, py] = global.get_pointer();
        return {
            capture: H._capture.active,
            hidden: [...H._hidden],
            pointer: [px, py],
            indicator: H._indicator.visible,
            magnifier: Main.magnifier ? {
                active: Main.magnifier.isActive(), tracking: Main.magnifier.isTrackingMouse(),
                sprite: Main.magnifier._mouseSprite?.opacity ?? null,
            } : null,
            visitor: {
                active: v.active, x: v.x, y: v.y, owner: v.owner,
                visible: v.sprite.actor.visible, opacity: v.sprite.actor.opacity,
                name: v.sprite.pill.text, color: v.sprite._color,
                ghost: v.ghost.actor.visible, local: v.local,
                buttons: [...v.buttons], keys: [...v.keys],
                size: v.sprite._area.width, ghostSize: v.ghost._area.width,
            },
        };
    }

    windows() {
        return global.get_window_actors().map(a => {
            const w = a.meta_window;
            const r = w.get_frame_rect();
            return {title: w.get_title(), x: r.x, y: r.y, w: r.width, h: r.height,
                focus: w.has_focus(), maximized: w.is_maximized?.() ?? null};
        });
    }

    ShotAsync([path], invocation) {
        const shooter = new Shell.Screenshot();
        const stream = Gio.File.new_for_path(path).replace(null, false, Gio.FileCreateFlags.NONE, null);
        shooter.screenshot(true, stream, (o, res) => {
            try {
                o.screenshot_finish(res);
                stream.close(null);
                invocation.return_value(null);
            } catch (e) {
                invocation.return_error_literal(Gio.DBusError, Gio.DBusError.FAILED, String(e));
            }
        });
    }

    Eval(code) {
        const fn = new Function('Main', 'global', 'T', 'St', 'Meta', 'GLib', code);
        return JSON.stringify(fn(Main, global, this, St, Meta, GLib) ?? null);
    }

    GetClipAsync([mime], invocation) {
        St.Clipboard.get_default().get_content(St.ClipboardType.CLIPBOARD, mime, (c, bytes) => {
            const data = bytes ? bytes.toArray() : new Uint8Array();
            invocation.return_value(new GLib.Variant('(ay)', [data]));
        });
    }
}
