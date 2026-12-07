"""Installs and enables Blip's GNOME Shell helper, which the app ships inside itself.

GNOME only loads a newly installed helper at the next login, so the app shows a
"log out and back in" note until the helper is running.
"""

import ast
import json
import logging
import os
import shutil
import subprocess

log = logging.getLogger('blip.helper')

UUID = 'blip-helper@cyborgcode.github.io'
VERSION = 2   # keep in sync with the helper's metadata.json and extension.js


def bundled_dir():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, 'helper', UUID)


def installed_dir():
    base = os.environ.get('XDG_DATA_HOME') or os.path.expanduser('~/.local/share')
    return os.path.join(base, 'gnome-shell', 'extensions', UUID)


def _version(path):
    try:
        with open(os.path.join(path, 'metadata.json')) as f:
            return int(json.load(f).get('version', 0))
    except (OSError, ValueError):
        return 0


def _enabled_list():
    try:
        out = subprocess.run(['gsettings', 'get', 'org.gnome.shell', 'enabled-extensions'],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not out or out.startswith('@as'):
        return []
    try:
        return list(ast.literal_eval(out))
    except (ValueError, SyntaxError):
        return None


def is_enabled():
    items = _enabled_list()
    return bool(items) and UUID in items


def ensure_installed(force=False):
    """Copy the bundled helper into place if it is missing or older (or always, with
    force), and enable it. Returns True if anything changed (a new login is then
    needed to load it)."""
    src, dst = bundled_dir(), installed_dir()
    changed = False
    if os.path.isdir(src) and (force or _version(dst) < _version(src)):
        if os.path.isdir(dst):
            shutil.rmtree(dst)
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns('gschemas.compiled'))
        schemas = os.path.join(dst, 'schemas')
        if os.path.isdir(schemas) and shutil.which('glib-compile-schemas'):
            subprocess.run(['glib-compile-schemas', schemas], capture_output=True, timeout=20)
        log.info('installed the GNOME Shell helper (version %d)', _version(dst))
        changed = True
    items = _enabled_list()
    if items is not None and UUID not in items:
        items.append(UUID)
        subprocess.run(['gsettings', 'set', 'org.gnome.shell', 'enabled-extensions', str(items)],
                       capture_output=True, timeout=5)
        log.info('enabled the GNOME Shell helper')
        changed = True
    try:
        if subprocess.run(['gsettings', 'get', 'org.gnome.shell', 'disable-user-extensions'],
                          capture_output=True, text=True, timeout=5).stdout.strip() == 'true':
            subprocess.run(['gsettings', 'set', 'org.gnome.shell', 'disable-user-extensions', 'false'],
                           capture_output=True, timeout=5)
            changed = True
    except (OSError, subprocess.SubprocessError):
        pass
    return changed


def uninstall():
    items = _enabled_list()
    if items and UUID in items:
        items.remove(UUID)
        subprocess.run(['gsettings', 'set', 'org.gnome.shell', 'enabled-extensions', str(items)],
                       capture_output=True, timeout=5)
    shutil.rmtree(installed_dir(), ignore_errors=True)
