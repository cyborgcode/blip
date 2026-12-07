"""Command line: linkdesk init | pair | run | arrange | status | headphones | doctor"""

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys

from . import config as C

EXT_UUID = 'linkdesk@linkdesk.local'
DAEMON_BUS = 'io.github.linkdesk.Daemon'
DAEMON_PATH = '/io/github/linkdesk/Daemon'


def _daemon_call(method, args=None, sig=None, reply='(s)'):
    from gi.repository import Gio, GLib
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    params = GLib.Variant(sig, args) if sig else None
    res = bus.call_sync(DAEMON_BUS, DAEMON_PATH, DAEMON_BUS, method, params,
                        GLib.VariantType.new(reply) if reply else None, Gio.DBusCallFlags.NONE, 3000, None)
    return res.unpack() if reply else None


def _name_has_owner(name):
    from gi.repository import Gio, GLib
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    res = bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                        'NameHasOwner', GLib.Variant('(s)', (name,)), GLib.VariantType.new('(b)'),
                        Gio.DBusCallFlags.NONE, 2000, None)
    return res.unpack()[0]


def cmd_init(args):
    if C.exists() and C.load().get('code') and not args.force:
        print('Already set up (pairing code: %s). Use --force to start over.' % C.load()['code'])
        return 1
    cfg = C.load()
    cfg['name'] = args.name or cfg['name']
    cfg['color'] = C.resolve_color(args.color or 'blue')
    cfg['code'] = C.new_pairing_code()
    if args.peer:
        cfg['peer_host'] = args.peer
    C.touch_shared(cfg)   # this machine's default arrangement wins when they first meet
    C.save(cfg)
    print('This machine is "%s".' % cfg['name'])
    print()
    print('  Pairing code:  %s' % cfg['code'])
    print()
    print('On the other machine run:')
    print('  linkdesk pair %s --name Laptop --color orange' % cfg['code'])
    print()
    print('Then start it here with:  systemctl --user restart linkdesk')
    return 0


def cmd_pair(args):
    try:
        code = C.format_code(C.normalize_code(args.code))
    except ValueError as e:
        print('Error: %s' % e)
        return 1
    cfg = C.load()
    cfg['code'] = code
    cfg['name'] = args.name or cfg['name']
    cfg['color'] = C.resolve_color(args.color or 'orange')
    if args.peer:
        cfg['peer_host'] = args.peer
    C.save(cfg)
    print('Paired. This machine is "%s".' % cfg['name'])
    print('Start it with:  systemctl --user restart linkdesk')
    return 0


def cmd_run(args):
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format='%(asctime)s %(levelname)-7s %(name)s: %(message)s', datefmt='%H:%M:%S')
    log = logging.getLogger('linkdesk')
    from . import net
    if not C.exists() or not C.load().get('code'):
        log.error('not set up yet: run `linkdesk init` on one machine and `linkdesk pair CODE` on the other')
        return 2
    if not net.psk_supported():
        log.error('Python %s is too old: LinkDesk needs Python 3.13 or newer (Ubuntu 25.04+)', sys.version.split()[0])
        return 2
    cfg = C.load()
    if args.port:
        cfg['port'] = args.port
    if args.peer:
        cfg['peer_host'] = args.peer
    from .daemon import Daemon
    kwargs = {}
    if args.no_input:
        from .inputs import NullInputs, NullMirror
        kwargs['inputs'] = NullInputs()
        kwargs['mirror_factory'] = NullMirror
    else:
        from .inputs import check_access
        for problem in check_access():
            log.error('%s', problem)
    Daemon(cfg, enable_audio=not args.no_audio, enable_discovery=not args.no_discovery, **kwargs).run()
    return 0


def cmd_arrange(args):
    from .arrange import main
    return main()


def cmd_status(args):
    try:
        st = json.loads(_daemon_call('GetStatus')[0])
    except Exception:
        print('LinkDesk is not running.  Start it with:  systemctl --user start linkdesk')
        return 1
    if args.json:
        print(json.dumps(st, indent=2))
        return 0
    me, peer = st['me'], st.get('peer') or {}
    print('This machine:  %s' % me['name'])
    if st['connected']:
        print('Connected to:  %s (%s)' % (peer.get('name'), peer.get('host')))
        where = {'here': 'on this machine', 'there': 'on %s' % peer.get('name')}.get(st['focus'], 'not shared yet (move it across the edge)')
        print('Cursor:        %s' % where)
    else:
        print('Connected to:  nothing yet - looking for %s' % (peer.get('name') or 'the other machine'))
    lay = st['layout']
    print('Arrangement:   %s is on the %s (offset %+d px)' % (peer.get('name') or 'other machine', lay['side'], lay['offset']))
    hp = {'here': 'plugged into this machine', 'there': 'plugged into %s' % peer.get('name'), None: 'off'}[st['headphones']]
    print('Headphones:    %s' % hp)
    if st.get('problem'):
        print('Problem:       %s' % st['problem'])
    return 0


def cmd_headphones(args):
    try:
        _daemon_call('SetHeadphones', (args.where,), '(s)', reply=None)
    except Exception as e:
        msg = getattr(e, 'message', str(e))
        print('Could not change it: %s' % msg)
        return 1
    print({'here': 'Headphones: this machine. The other machine\'s sound will come here while the cursor is there.',
           'there': 'Headphones: the other machine. This machine\'s sound goes there while the cursor is here.',
           'off': 'Sound stays on each machine.'}[args.where])
    return 0


def cmd_doctor(args):
    ok = True

    def check(label, good, fix=''):
        nonlocal ok
        print('  %s %s' % ('✓' if good else '✗', label))
        if not good:
            ok = False
            if fix:
                print('      → %s' % fix)

    from . import net
    print('LinkDesk doctor')
    check('Python %s supports TLS pre-shared keys' % sys.version.split()[0], net.psk_supported(),
          'needs Python 3.13+ (Ubuntu 25.04 or newer)')
    try:
        import evdev  # noqa: F401
        has_evdev = True
    except ImportError:
        has_evdev = False
    check('python3-evdev installed', has_evdev, 'sudo apt install python3-evdev')
    if has_evdev:
        from .inputs import check_access
        problems = check_access()
        check('can read input devices and create virtual ones', not problems, '; '.join(problems))
    desktop = os.environ.get('XDG_CURRENT_DESKTOP', '')
    check('GNOME session (%s, %s)' % (desktop or '?', os.environ.get('XDG_SESSION_TYPE', '?')), 'GNOME' in desktop)
    ext_dir = os.path.expanduser('~/.local/share/gnome-shell/extensions/' + EXT_UUID)
    check('shell extension installed', os.path.isdir(ext_dir), 'run install.sh')
    try:
        enabled = EXT_UUID in subprocess.run(['gsettings', 'get', 'org.gnome.shell', 'enabled-extensions'],
                                             capture_output=True, text=True).stdout
    except FileNotFoundError:
        enabled = False
    check('shell extension enabled', enabled, 'gnome-extensions enable %s' % EXT_UUID)
    try:
        running = _name_has_owner('io.github.linkdesk.Shell')
    except Exception:
        running = False
    check('shell extension running', running, 'log out and back in (GNOME loads new extensions at login)')
    check('paired (config has a pairing code)', C.exists() and bool(C.load().get('code')),
          'linkdesk init  (first machine)  /  linkdesk pair CODE  (second machine)')
    try:
        daemon = _name_has_owner(DAEMON_BUS)
    except Exception:
        daemon = False
    check('daemon running', daemon, 'systemctl --user start linkdesk ; journalctl --user -u linkdesk -f')
    if daemon:
        st = json.loads(_daemon_call('GetStatus')[0])
        check('connected to the other machine', st['connected'],
              'make sure both are on the same network and the daemon runs on both; '
              'or set the address: linkdesk run --peer <ip>')
    from . import audio
    check('audio tools (pactl, parec, pacat)', audio.available(), 'sudo apt install pulseaudio-utils')
    print()
    print('All good.' if ok else 'Fix the ✗ items above.')
    return 0 if ok else 1


def main(argv=None):
    p = argparse.ArgumentParser(prog='linkdesk', description='Share one keyboard, mouse, touchpad and headphones '
                                                             'between two GNOME computers.')
    sub = p.add_subparsers(dest='cmd', required=True)

    s = sub.add_parser('init', help='set up the first machine and print a pairing code')
    s.add_argument('--name', help='name shown on the cursor label (default: hostname)')
    s.add_argument('--color', help='cursor color: %s or #rrggbb (default blue)' % ', '.join(C.COLORS))
    s.add_argument('--peer', help='address of the other machine, if automatic discovery does not work')
    s.add_argument('--force', action='store_true', help='make a new pairing code even if already set up')
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser('pair', help='set up the second machine with the code from `linkdesk init`')
    s.add_argument('code')
    s.add_argument('--name', help='name shown on the cursor label (default: hostname)')
    s.add_argument('--color', help='cursor color (default orange)')
    s.add_argument('--peer', help='address of the other machine, if automatic discovery does not work')
    s.set_defaults(fn=cmd_pair)

    s = sub.add_parser('run', help='run the daemon in the foreground (systemd does this for you)')
    s.add_argument('-v', '--verbose', action='store_true')
    s.add_argument('--peer', help='connect to this address instead of discovering it')
    s.add_argument('--port', type=int, help=argparse.SUPPRESS)
    s.add_argument('--no-input', action='store_true', help=argparse.SUPPRESS)
    s.add_argument('--no-audio', action='store_true', help='do not switch sound')
    s.add_argument('--no-discovery', action='store_true', help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_run)

    s = sub.add_parser('arrange', help='open the window to arrange the two screens')
    s.set_defaults(fn=cmd_arrange)

    s = sub.add_parser('status', help='show connection status')
    s.add_argument('--json', action='store_true')
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser('headphones', help='say which machine the headphones are plugged into')
    s.add_argument('where', choices=['here', 'there', 'off'])
    s.set_defaults(fn=cmd_headphones)

    s = sub.add_parser('doctor', help='check that everything is installed and working')
    s.set_defaults(fn=cmd_doctor)

    args = p.parse_args(argv)
    return args.fn(args) or 0
