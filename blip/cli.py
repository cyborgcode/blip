"""Entry point.

    blip                  open the Blip window (starts Blip if it isn't running)
    blip --background     start Blip without a window (what runs at login)
    blip status | doctor | init | pair CODE | headphones ... | listen ...
"""

import argparse
import json
import logging
import os
import sys

from . import APP_ID, config as C

SERVICE_PATH = '/io/github/cyborgcode/Blip/Service'
SERVICE_IFACE = 'io.github.cyborgcode.Blip.Service'
COMMANDS = ('status', 'doctor', 'init', 'pair', 'headphones', 'listen')


def _bus():
    from gi.repository import Gio
    return Gio.bus_get_sync(Gio.BusType.SESSION, None)


def _call(method, sig=None, args=None, reply='(s)'):
    from gi.repository import Gio, GLib
    res = _bus().call_sync(APP_ID, SERVICE_PATH, SERVICE_IFACE, method, GLib.Variant(sig, args) if sig else None,
                           GLib.VariantType.new(reply) if reply else None, Gio.DBusCallFlags.NO_AUTO_START,
                           3000, None)
    return res.unpack() if reply else None


def _has_owner(name):
    from gi.repository import Gio, GLib
    res = _bus().call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                           'NameHasOwner', GLib.Variant('(s)', (name,)), GLib.VariantType.new('(b)'),
                           Gio.DBusCallFlags.NONE, 2000, None)
    return res.unpack()[0]


def _running():
    try:
        return _has_owner(APP_ID)
    except Exception:
        return False


def cmd_status(args):
    try:
        st = json.loads(_call('GetStatus')[0])
    except Exception:
        print('Blip is not running. Open it from the app grid, or run:  blip')
        return 1
    if args.json:
        print(json.dumps(st, indent=2))
        return 0
    me, peer = st['me'], st.get('peer') or {}
    pname = peer.get('name') or 'the other computer'
    print('This computer:  %s' % me['name'])
    if not st['paired']:
        print('Not paired yet. Open Blip to pair.')
        return 0
    if st['connected']:
        print('Connected to:   %s (%s)' % (pname, peer.get('host')))
        cursor = 'on %s' % pname if st['away'] else 'here'
        print('Your cursor:    %s' % cursor)
        if st['visitor']:
            print('Visitor:        %s\'s cursor is on this screen' % pname)
    else:
        print('Connected to:   nothing yet, looking for %s' % pname)
    lay = st['layout']
    print('Arrangement:    %s is on the %s (offset %+d px)' % (pname, lay['side'], lay['offset']))
    hp = st['headphones']
    if hp:
        where = 'this computer' if hp == me['id'] else pname
        hear = me['name'] if st['listen'] in (None, me['id']) else pname
        print('Headphones:     plugged into %s, playing %s' % (where, hear))
    print('Clipboard:      %s' % ('shared' if st['clipboard'] else 'not shared'))
    if not st['helper']:
        print('Note:           log out and back in once to finish setting up Blip')
    if st.get('problem'):
        print('Problem:        %s' % st['problem'])
    return 0


def cmd_init(args):
    if _running():
        if args.name or args.color:
            _call('SetIdentity', '(ss)', (args.name or '', args.color or 'blue'), reply=None)
        st = json.loads(_call('GetStatus')[0])
        if st['paired'] and not args.force:
            print('Already paired (code %s). Use --force to make a new code.' % st['code'])
            return 1
        code = _call('CreateCode')[0]
    else:
        cfg = C.load()
        if cfg.get('code') and not args.force:
            print('Already paired (code %s). Use --force to make a new code.' % cfg['code'])
            return 1
        cfg['name'] = args.name or cfg['name']
        cfg['color'] = C.resolve_color(args.color or 'blue')
        cfg['code'] = code = C.new_pairing_code()
        C.touch_shared(cfg)
        C.save(cfg)
    print('Pairing code:  %s' % code)
    print('On the other computer, open Blip and enter it, or run:  blip pair %s' % code)
    return 0


def cmd_pair(args):
    try:
        code = C.format_code(C.normalize_code(args.code))
    except ValueError as e:
        print('Error: %s' % e)
        return 1
    if _running():
        _call('SetIdentity', '(ss)', (args.name or '', args.color or 'orange'), reply=None)
        _call('Pair', '(s)', (code,), reply=None)
    else:
        cfg = C.load()
        cfg['code'] = code
        cfg['name'] = args.name or cfg['name']
        cfg['color'] = C.resolve_color(args.color or 'orange')
        C.save(cfg)
    print('Paired.')
    return 0


def _set(method, value, ok):
    try:
        _call(method, '(s)', (value,), reply=None)
    except Exception as e:
        print('Could not change it: %s' % getattr(e, 'message', e))
        return 1
    print(ok)
    return 0


def cmd_headphones(args):
    return _set('SetHeadphones', args.where, {'here': 'Headphones: plugged into this computer.',
                                              'there': 'Headphones: plugged into the other computer.',
                                              'off': 'Headphones: not used.'}[args.where])


def cmd_listen(args):
    return _set('SetListen', args.who, 'Switched.')


def cmd_doctor(args):
    import subprocess
    from . import helper, net, shell
    ok = True

    def check(label, good, fix=''):
        nonlocal ok
        print('  %s %s' % ('✓' if good else '✗', label))
        if not good:
            ok = False
            if fix:
                print('      → %s' % fix)

    print('Blip doctor')
    check('Python %s supports encrypted pairing' % sys.version.split()[0], net.psk_supported(),
          'Blip needs Python 3.13 or newer (Ubuntu 25.04 or later)')
    desktop = os.environ.get('XDG_CURRENT_DESKTOP', '')
    check('GNOME session (%s, %s)' % (desktop or '?', os.environ.get('XDG_SESSION_TYPE', '?')), 'GNOME' in desktop)
    check('GNOME Shell helper installed', os.path.isdir(helper.installed_dir()), 'open Blip once, or run install.sh')
    check('GNOME Shell helper enabled', helper.is_enabled(), 'open Blip once, or run install.sh')
    try:
        running = _has_owner(shell.BUS_NAME)
    except Exception:
        running = False
    check('GNOME Shell helper running', running, 'log out and back in (GNOME loads it at login)')
    check('paired', C.exists() and bool(C.load().get('code')), 'open Blip and pair the two computers')
    up = _running()
    check('Blip is running', up, 'open Blip, or: systemctl --user start blip')
    if up:
        st = json.loads(_call('GetStatus')[0])
        check('connected to the other computer', st['connected'],
              'both computers must be on the same network with Blip running; if your router blocks '
              'discovery, set "peer_host" to the other computer\'s address in ~/.config/blip/config.json')
    from . import audio
    check('sound tools (pactl, parec, pacat)', audio.available(), 'sudo apt install pulseaudio-utils')
    try:
        fw = subprocess.run(['systemctl', 'is-active', 'ufw'], capture_output=True, text=True).stdout.strip()
    except OSError:
        fw = ''
    if fw == 'active':
        print('  ! The ufw firewall is on. If the computers can\'t find each other, run:')
        print('      sudo ufw allow 24850/tcp && sudo ufw allow 24851/udp')
    print()
    print('All good.' if ok else 'Fix the ✗ items above.')
    return 0 if ok else 1


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in COMMANDS:
        p = argparse.ArgumentParser(prog='blip')
        sub = p.add_subparsers(dest='cmd', required=True)
        s = sub.add_parser('status', help='show the connection status')
        s.add_argument('--json', action='store_true')
        s.set_defaults(fn=cmd_status)
        s = sub.add_parser('doctor', help='check that everything is set up')
        s.set_defaults(fn=cmd_doctor)
        s = sub.add_parser('init', help='make a pairing code on the first computer')
        s.add_argument('--name')
        s.add_argument('--color')
        s.add_argument('--force', action='store_true')
        s.set_defaults(fn=cmd_init)
        s = sub.add_parser('pair', help='pair with the code from the first computer')
        s.add_argument('code')
        s.add_argument('--name')
        s.add_argument('--color')
        s.set_defaults(fn=cmd_pair)
        s = sub.add_parser('headphones', help='which computer the headphones are plugged into')
        s.add_argument('where', choices=['here', 'there', 'off'])
        s.set_defaults(fn=cmd_headphones)
        s = sub.add_parser('listen', help='which computer you hear in the headphones')
        s.add_argument('who', choices=['here', 'there', 'toggle'])
        s.set_defaults(fn=cmd_listen)
        args = p.parse_args(argv)
        return args.fn(args) or 0

    p = argparse.ArgumentParser(prog='blip', description='Use two GNOME computers side by side, '
                                                         'each with its own cursor.',
                                epilog='Other commands: %s' % ', '.join(COMMANDS))
    p.add_argument('--background', action='store_true', help='start without opening the window')
    p.add_argument('-v', '--verbose', action='store_true')
    p.add_argument('--peer', help='address of the other computer, if discovery does not find it')
    p.add_argument('--port', type=int, help=argparse.SUPPRESS)
    p.add_argument('--no-audio', action='store_true', help=argparse.SUPPRESS)
    p.add_argument('--no-discovery', action='store_true', help=argparse.SUPPRESS)
    p.add_argument('--no-helper-install', action='store_true', help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format='%(asctime)s %(levelname)-7s %(name)s: %(message)s', datefmt='%H:%M:%S')
    from .app import run
    return run({'peer': args.peer, 'port': args.port, 'no_audio': args.no_audio,
                'no_discovery': args.no_discovery, 'no_helper_install': args.no_helper_install},
               args.background)
