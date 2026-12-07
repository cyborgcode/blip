// Test-only helper loaded into a private headless GNOME Shell: screenshots and state queries.
import Gio from 'gi://Gio';
import Shell from 'gi://Shell';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const XML = `<node><interface name="io.ldtest">
  <method name="Shot"><arg type="s" name="path" direction="in"/></method>
  <method name="Eval"><arg type="s" name="code" direction="in"/><arg type="s" name="json" direction="out"/></method>
</interface></node>`;

export default class TestHelper extends Extension {
    enable() {
        this._dbus = Gio.DBusExportedObject.wrapJSObject(XML, this);
        this._dbus.export(Gio.DBus.session, '/io/ldtest');
        this._name = Gio.bus_own_name_on_connection(Gio.DBus.session, 'io.ldtest', 0, null, null);
    }

    disable() {
        this._dbus.unexport();
        Gio.bus_unown_name(this._name);
    }

    ShotAsync([path], invocation) {
        const shooter = new Shell.Screenshot();
        const stream = Gio.File.new_for_path(path).replace(null, false, Gio.FileCreateFlags.NONE, null);
        shooter.screenshot(false, stream, (o, res) => {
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
        const fn = new Function('Main', 'global', code);
        return JSON.stringify(fn(Main, global) ?? null);
    }
}
