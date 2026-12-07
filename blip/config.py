"""Configuration, pairing codes and shared settings."""

import copy
import hashlib
import hmac
import json
import os
import secrets
import socket
import time

DEFAULT_PORT = 24850
DISCOVERY_PORT = 24851

COLORS = {
    'blue': '#2f7de1',
    'orange': '#e0613a',
    'green': '#22a06b',
    'purple': '#8a5cf6',
    'pink': '#e0457b',
    'teal': '#0e9f9f',
    'red': '#d93f3f',
    'yellow': '#d4a017',
}

# 31 symbols without look-alikes (no 0/O, 1/I/L).
_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'
_CODE_LEN = 20  # ~99 bits


def config_dir():
    override = os.environ.get('BLIP_CONFIG_DIR')
    if override:
        return override
    base = os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config')
    return os.path.join(base, 'blip')


def config_path():
    return os.path.join(config_dir(), 'config.json')


def new_pairing_code():
    raw = ''.join(secrets.choice(_ALPHABET) for _ in range(_CODE_LEN))
    return format_code(raw)


def normalize_code(code):
    raw = ''.join(ch for ch in code.upper() if ch.isalnum())
    if len(raw) != _CODE_LEN or any(ch not in _ALPHABET for ch in raw):
        raise ValueError('A pairing code is %d letters and digits, like KQ7M-X2PD-…. '
                         'Copy it exactly as the other machine shows it.' % _CODE_LEN)
    return raw


def format_code(raw):
    return '-'.join(raw[i:i + 4] for i in range(0, len(raw), 4))


def psk_from_code(code):
    return hashlib.sha256(b'blip-psk-v1:' + normalize_code(code).encode()).digest()


def group_id(code):
    """Public identifier for a pairing, used in discovery beacons. Reveals nothing about the key."""
    return hmac.new(psk_from_code(code), b'blip-group', hashlib.sha256).hexdigest()[:16]


def resolve_color(value):
    if not value:
        return COLORS['blue']
    value = value.strip()
    if value.lower() in COLORS:
        return COLORS[value.lower()]
    if value.startswith('#') and len(value) in (4, 7):
        int(value[1:], 16)
        return value.lower()
    raise ValueError('color must be a name (%s) or #rrggbb' % ', '.join(COLORS))


def color_name(hex_value):
    for name, value in COLORS.items():
        if value == (hex_value or '').lower():
            return name
    return None


DEFAULTS = {
    'node_id': None,
    'name': None,
    'color': COLORS['blue'],
    'code': None,
    'port': DEFAULT_PORT,
    # Optional fixed address of the other machine. Leave empty to find it automatically.
    'peer_host': None,
    # Settings both machines agree on. The newest copy wins when they connect.
    'shared': {
        'layout': {'side': 'right', 'offset': 0},  # where the *peer* sits relative to this machine
        'headphones': None,  # node id of the machine the headphones are plugged into
        'listen': None,      # node id of the machine whose sound plays in the headphones
        'ts': 0.0,
    },
    'clipboard': True,       # share the clipboard with the other machine
    # Last seen info about the peer, so the window works offline.
    'peer_cache': {'name': None, 'color': None, 'screen': None},
}


def _merge(base, extra):
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def default_name():
    host = socket.gethostname().split('.')[0]
    return host[:1].upper() + host[1:] if host else 'This computer'


def load():
    path = config_path()
    data = {}
    if os.path.exists(path):
        with open(path) as f:
            data = json.load(f)
    cfg = _merge(DEFAULTS, data)
    if not cfg['node_id']:
        cfg['node_id'] = secrets.token_hex(8)
    if not cfg['name']:
        cfg['name'] = default_name()
    return cfg


def save(cfg):
    d = config_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    path = config_path()
    tmp = path + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(cfg, f, indent=2)
        f.write('\n')
    os.replace(tmp, path)


def exists():
    return os.path.exists(config_path())


def touch_shared(cfg):
    cfg['shared']['ts'] = time.time()
