"""Test-only: shows Blip's Arrange screens dialog for a given status, for screenshots."""
import json
import sys

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw  # noqa: E402

from blip.arrange import ArrangeDialog  # noqa: E402

status = json.loads(sys.argv[1])


def activate(app):
    win = Adw.ApplicationWindow(application=app, title='Arrange test', default_width=900, default_height=660)
    win.set_content(Adw.Bin())
    win.present()
    ArrangeDialog(status, lambda layout: None).present(win)


app = Adw.Application(application_id='io.github.cyborgcode.BlipArrangeTest')
app.connect('activate', activate)
app.run([])
