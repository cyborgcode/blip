"""The Blip app. One process runs the background service (connection, cursors,
clipboard, sound) and shows the window when you open Blip from the app grid or the
top-bar icon. Closing the window keeps Blip running; Quit stops it."""

import logging
import os
import signal

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('Gdk', '4.0')
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import APP_ID, __version__, config as C, helper  # noqa: E402
from .arrange import ArrangeDialog, describe  # noqa: E402
from .service import Service  # noqa: E402

log = logging.getLogger('blip.app')

COLOR_NAMES = list(C.COLORS)
SOURCE_DATA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data', 'icons')


class BlipApp(Adw.Application):
    def __init__(self, opts):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.opts = opts
        self.service = None
        self.window = None
        self.helper_installed_now = False
        self._dbus_conn = None

    def do_dbus_register(self, connection, object_path):
        self._dbus_conn = connection
        return Adw.Application.do_dbus_register(self, connection, object_path)

    def do_startup(self):
        Adw.Application.do_startup(self)
        self.hold()     # keep running in the background without a window
        GLib.set_application_name('Blip')
        if os.path.isdir(SOURCE_DATA) and Gdk.Display.get_default():
            Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(SOURCE_DATA)
        if not self.opts.get('no_helper_install'):
            try:
                self.helper_installed_now = helper.ensure_installed()
            except Exception as e:
                log.warning('could not install the GNOME Shell helper: %s', e)

        cfg = C.load()
        if not C.exists():
            C.save(cfg)
        if self.opts.get('port'):
            cfg['port'] = self.opts['port']
        if self.opts.get('peer'):
            cfg['peer_host'] = self.opts['peer']
        self.service = Service(cfg, enable_audio=not self.opts.get('no_audio'),
                               enable_discovery=not self.opts.get('no_discovery'),
                               bus=self._dbus_conn or self.get_dbus_connection())
        self.service.on_open = self.show_window
        if self._dbus_conn:
            self.service.export(self._dbus_conn)
        self.service.start()

        for name, fn in (('show', lambda *a: self.show_window()), ('quit', lambda *a: self.quit()),
                         ('about', lambda *a: self._about())):
            action = Gio.SimpleAction.new(name, None)
            action.connect('activate', fn)
            self.add_action(action)
        self.set_accels_for_action('app.quit', ['<Control>q'])
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda *a: (self.quit(), False)[1])

    def do_command_line(self, command_line):
        args = command_line.get_arguments()[1:]
        if '--background' not in args:
            self.show_window()
        return 0

    def do_shutdown(self):
        if self.service:
            self.service.shutdown()
            self.service.unexport()
        Adw.Application.do_shutdown(self)

    def show_window(self):
        if self.window is None:
            self.window = MainWindow(self)
        self.window.present()

    def _about(self):
        dlg = Adw.AboutDialog(application_name='Blip', application_icon=APP_ID, version=__version__,
                              developer_name='cyborgcode', website='https://github.com/cyborgcode/blip',
                              comments='Use your desktop and laptop side by side, each with its own cursor.')
        dlg.present(self.window)


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title='Blip', default_width=560, default_height=660)
        self.set_hide_on_close(True)
        self.app = app
        self.service = app.service
        self._updating = False
        self._names = None
        self._dialog_open = False

        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        menu = Gio.Menu()
        menu.append('About Blip', 'app.about')
        menu.append('Quit Blip', 'app.quit')
        header.pack_end(Gtk.MenuButton(icon_name='open-menu-symbolic', menu_model=menu,
                                       tooltip_text='Main menu'))
        view.add_top_bar(header)
        self.banner = Adw.Banner()
        view.add_top_bar(self.banner)
        self.toasts = Adw.ToastOverlay()
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.stack.add_named(self._build_pairing(), 'pair')
        self.stack.add_named(self._build_main(), 'main')
        self.toasts.set_child(self.stack)
        view.set_content(self.toasts)
        self.set_content(view)

        self.service.listeners.append(self._on_status)
        self._on_status(self.service.status())

    # ------------------------------------------------------------------ pairing page
    def _build_pairing(self):
        page = Adw.PreferencesPage()
        intro = Adw.StatusPage(icon_name=APP_ID, title='Pair your two computers',
                               description='Install Blip on both computers. Create a code on one of '
                                           'them, then enter it on the other.')
        intro.add_css_class('compact')
        g0 = Adw.PreferencesGroup()
        g0.add(intro)
        page.add(g0)

        g1 = Adw.PreferencesGroup(title='This computer')
        self.pair_name = Adw.EntryRow(title='Name shown on its cursor')
        self.pair_name.set_text(self.service.name)
        g1.add(self.pair_name)
        page.add(g1)

        g2 = Adw.PreferencesGroup(title='First computer',
                                  description='Start here on one of the two computers.')
        create = Adw.ButtonRow(title='Create a pairing code')
        create.add_css_class('suggested-action')
        create.connect('activated', self._create_code)
        g2.add(create)
        page.add(g2)

        g3 = Adw.PreferencesGroup(title='Second computer',
                                  description='Enter the code the other computer shows.')
        self.code_row = Adw.EntryRow(title='Pairing code', show_apply_button=True)
        self.code_row.connect('apply', self._enter_code)
        self.code_row.connect('entry-activated', self._enter_code)
        g3.add(self.code_row)
        page.add(g3)
        return page

    def _save_pair_name(self):
        name = self.pair_name.get_text().strip()
        if name:
            self.service.set_name(name)

    def _create_code(self, *_):
        self._save_pair_name()
        self.service.set_color('blue')
        self.service.create_code()
        self.toast('Now enter this code on the other computer')

    def _enter_code(self, *_):
        self._save_pair_name()
        try:
            self.service.pair(self.code_row.get_text())
        except ValueError as e:
            self.toast(str(e))
            return
        self.service.set_color('orange')
        self.code_row.set_text('')
        self.toast('Paired. Looking for the other computer…')

    # ------------------------------------------------------------------ main page
    def _build_main(self):
        page = Adw.PreferencesPage()

        g = Adw.PreferencesGroup()
        self.peer_row = Adw.ActionRow(title='Other computer')
        self.peer_icon = Gtk.Image(icon_name='network-wireless-symbolic', pixel_size=24)
        self.peer_row.add_prefix(self.peer_icon)
        g.add(self.peer_row)
        page.add(g)

        g = Adw.PreferencesGroup(title='This computer')
        self.name_row = Adw.EntryRow(title='Name', show_apply_button=True)
        self.name_row.connect('apply', lambda r: self.service.set_name(r.get_text()))
        g.add(self.name_row)
        self.color_row = Adw.ComboRow(title='Cursor color',
                                      subtitle='How your cursor looks on the other screen',
                                      model=Gtk.StringList.new([n.capitalize() for n in COLOR_NAMES]))
        self.color_row.connect('notify::selected', self._color_changed)
        g.add(self.color_row)
        page.add(g)

        g = Adw.PreferencesGroup(title='Screens')
        self.arrange_row = Adw.ActionRow(title='Arrange screens', activatable=True)
        self.arrange_row.add_suffix(Gtk.Image(icon_name='go-next-symbolic'))
        self.arrange_row.connect('activated', self._arrange)
        g.add(self.arrange_row)
        hint = Adw.ActionRow(title='Bring your cursor home', subtitle='Ctrl + Alt + Shift + Esc')
        hint.add_css_class('property')
        g.add(hint)
        page.add(g)

        self.sound_group = Adw.PreferencesGroup(title='Sound',
                                                description='One pair of headphones for both computers.')
        self.hp_row = Adw.ComboRow(title='Headphones are plugged into')
        self.hp_row.connect('notify::selected', self._headphones_changed)
        self.sound_group.add(self.hp_row)
        self.listen_row = Adw.ComboRow(title='Play sound from',
                                       subtitle='Switch any time with Super + Alt + H or the top-bar icon')
        self.listen_row.connect('notify::selected', self._listen_changed)
        self.sound_group.add(self.listen_row)
        page.add(self.sound_group)

        g = Adw.PreferencesGroup(title='Clipboard')
        self.clip_row = Adw.SwitchRow(title='Share the clipboard',
                                      subtitle='Copy on one computer, paste on the other (text and images)')
        self.clip_row.connect('notify::active', self._clip_changed)
        g.add(self.clip_row)
        page.add(g)

        g = Adw.PreferencesGroup(title='Pairing')
        self.code_info = Adw.ActionRow(title='Pairing code')
        self.code_info.add_css_class('property')
        copy = Gtk.Button(icon_name='edit-copy-symbolic', valign=Gtk.Align.CENTER, tooltip_text='Copy')
        copy.add_css_class('flat')
        copy.connect('clicked', self._copy_code)
        self.code_info.add_suffix(copy)
        g.add(self.code_info)
        unpair = Adw.ButtonRow(title='Unpair…')
        unpair.add_css_class('destructive-action')
        unpair.connect('activated', self._unpair)
        g.add(unpair)
        page.add(g)
        return page

    # ------------------------------------------------------------------ updates
    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=4))

    def _on_status(self, st):
        self._updating = True
        try:
            self._apply_status(st)
        finally:
            self._updating = False

    def _apply_status(self, st):
        self.stack.set_visible_child_name('main' if st['paired'] else 'pair')
        if not st['helper']:
            self.banner.set_title('Log out and back in once to finish setting up Blip.')
            self.banner.set_revealed(True)
        elif st['helper_version'] < helper.VERSION:
            self.banner.set_title('Log out and back in to finish updating Blip.')
            self.banner.set_revealed(True)
        elif st.get('problem'):
            self.banner.set_title(st['problem'])
            self.banner.set_revealed(True)
        else:
            self.banner.set_revealed(False)

        me, peer = st['me'], st.get('peer') or {}
        peer_name = peer.get('name') or 'Other computer'
        self.peer_row.set_title(peer_name)
        if st['connected']:
            sub = 'Connected'
            if peer.get('host'):
                sub += ' · %s' % peer['host']
            if st['away']:
                sub = 'Your cursor is on %s' % peer_name
            elif st['visitor']:
                sub = '%s\'s cursor is on this screen' % peer_name
            self.peer_icon.set_from_icon_name('emblem-ok-symbolic')
        else:
            sub = 'Looking for it on your network…'
            self.peer_icon.set_from_icon_name('network-wireless-acquiring-symbolic')
        self.peer_row.set_subtitle(sub)

        if not self.name_row.has_focus() and self.name_row.get_text() != me['name']:
            self.name_row.set_text(me['name'])
        cname = C.color_name(me['color'])
        if cname in COLOR_NAMES:
            self.color_row.set_selected(COLOR_NAMES.index(cname))

        self.arrange_row.set_subtitle(describe(st['layout'], me['name'], peer_name))

        names = (me['name'], peer_name)
        if names != self._names:
            self._names = names
            self.hp_row.set_model(Gtk.StringList.new(['Not used', '%s (this computer)' % me['name'], peer_name]))
            self.listen_row.set_model(Gtk.StringList.new([me['name'], peer_name]))
        hp = st['headphones']
        self.hp_row.set_selected(0 if not hp else (1 if hp == me['id'] else 2))
        self.listen_row.set_selected(0 if st['listen'] in (None, me['id']) else 1)
        self.listen_row.set_sensitive(bool(hp) and st['connected'])
        self.sound_group.set_sensitive(st['audio'])
        if not st['audio']:
            from . import audio
            self.sound_group.set_description('Sound sharing is turned off.' if audio.available()
                                             else 'To share sound, install pulseaudio-utils.')

        self.clip_row.set_active(st['clipboard'])
        self.code_info.set_subtitle(st.get('code') or '')

    # ------------------------------------------------------------------ actions
    def _color_changed(self, row, _):
        if not self._updating:
            self.service.set_color(COLOR_NAMES[row.get_selected()])

    def _headphones_changed(self, row, _):
        if self._updating:
            return
        try:
            self.service.set_headphones(['off', 'here', 'there'][row.get_selected()])
        except ValueError as e:
            self.toast(str(e).capitalize())
            self._on_status(self.service.status())

    def _listen_changed(self, row, _):
        if self._updating:
            return
        try:
            self.service.set_listen(['here', 'there'][row.get_selected()])
        except ValueError as e:
            self.toast(str(e).capitalize())
            self._on_status(self.service.status())

    def _clip_changed(self, row, _):
        if not self._updating:
            self.service.set_clipboard_sharing(row.get_active())

    def _arrange(self, *_):
        def apply(layout):
            self.service.set_layout(layout)
            self.toast('Screen arrangement saved on both computers')
        ArrangeDialog(self.service.status(), apply).present(self)

    def _copy_code(self, *_):
        code = self.service.cfg.get('code') or ''
        self.get_clipboard().set(code)
        self.toast('Pairing code copied')

    def _unpair(self, *_):
        dlg = Adw.AlertDialog(heading='Unpair the two computers?',
                              body='They stop sharing until you pair them again with a new code.')
        dlg.add_response('cancel', 'Cancel')
        dlg.add_response('unpair', 'Unpair')
        dlg.set_response_appearance('unpair', Adw.ResponseAppearance.DESTRUCTIVE)

        def done(d, response):
            if response == 'unpair':
                self.service.unpair()
        dlg.connect('response', done)
        dlg.present(self)


def run(opts, background):
    app = BlipApp(opts)
    argv = ['blip'] + (['--background'] if background else [])
    return app.run(argv)
