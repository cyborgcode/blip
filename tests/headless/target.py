"""Test-only GTK window: records clicks, scrolls and typed text into a JSON file."""
import json
import os
import sys

import gi

gi.require_version('Gtk', '4.0')
from gi.repository import Gtk  # noqa: E402

OUT = sys.argv[1]
state = {'clicks': [], 'scrolls': 0, 'text': '', 'ready': False}


def save():
    with open(OUT + '.tmp', 'w') as f:
        json.dump(state, f)
    os.replace(OUT + '.tmp', OUT)


def activate(app):
    win = Gtk.ApplicationWindow(application=app, title='Blip test target')
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=24, margin_start=24,
                  margin_end=24, margin_bottom=24)
    box.append(Gtk.Label(label='Blip test target: clicks and typing from either computer land here', xalign=0))
    view = Gtk.TextView(vexpand=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
    box.append(view)
    win.set_child(box)
    buf = view.get_buffer()

    click = Gtk.GestureClick(button=0)
    click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    click.connect('pressed', lambda g, n, x, y: (state['clicks'].append([g.get_current_button(), x, y]), save()))
    win.add_controller(click)
    scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.BOTH_AXES)
    scroll.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    scroll.connect('scroll', lambda c, dx, dy: (state.__setitem__('scrolls', state['scrolls'] + 1), save()) and False)
    win.add_controller(scroll)
    buf.connect('changed', lambda bf: (state.__setitem__('text', bf.get_text(bf.get_start_iter(), bf.get_end_iter(), False)), save()))

    def mapped(*_):
        view.grab_focus()
        state['ready'] = True
        save()
    win.connect('map', mapped)
    win.maximize()
    win.present()


app = Gtk.Application(application_id='io.github.cyborgcode.BlipTestTarget')
app.connect('activate', activate)
app.run([])
