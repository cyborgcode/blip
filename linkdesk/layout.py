"""Screen arrangement math. Pure functions, no I/O.

Each machine's "screen" is the bounding box of its monitors in GNOME logical pixels.
The layout says where the *peer's* screen sits relative to this machine's screen:
a side (left/right/top/bottom) and an offset along that edge, exactly like dragging
monitors around in GNOME's Displays settings.
"""

OPPOSITE = {'left': 'right', 'right': 'left', 'top': 'bottom', 'bottom': 'top'}
SIDES = ('left', 'right', 'top', 'bottom')

# How far inside the edge the pointer lands on the other screen, so it does not
# immediately bounce back.
ENTRY_INSET = 2


def bounds(monitors):
    """Bounding box (x0, y0, x1, y1) of a monitor list, half-open."""
    if not monitors:
        return (0, 0, 1920, 1080)
    x0 = min(m['x'] for m in monitors)
    y0 = min(m['y'] for m in monitors)
    x1 = max(m['x'] + m['width'] for m in monitors)
    y1 = max(m['y'] + m['height'] for m in monitors)
    return (x0, y0, x1, y1)


def mirror(layout):
    """The same arrangement seen from the peer's side."""
    return {'side': OPPOSITE[layout['side']], 'offset': -int(layout['offset'])}


def peer_rect(my_bounds, peer_size, layout):
    mx0, my0, mx1, my1 = my_bounds
    pw, ph = peer_size
    side, off = layout['side'], int(layout['offset'])
    if side == 'right':
        return (mx1, my0 + off, mx1 + pw, my0 + off + ph)
    if side == 'left':
        return (mx0 - pw, my0 + off, mx0, my0 + off + ph)
    if side == 'bottom':
        return (mx0 + off, my1, mx0 + off + pw, my1 + ph)
    if side == 'top':
        return (mx0 + off, my0 - ph, mx0 + off + pw, my0)
    raise ValueError(side)


def zones(monitors, peer_size, layout):
    """1px-thick hot strips on this machine's screen that lead to the peer.

    Only monitor edges that lie on the outer boundary facing the peer count, and each
    strip is clipped to the part of the edge that actually touches the peer's screen.
    Returns a list of dicts {id, x0, y0, x1, y1} (half-open rectangles).
    """
    b = bounds(monitors)
    pr = peer_rect(b, peer_size, layout)
    side = layout['side']
    out = []
    for i, m in enumerate(monitors or [{'x': b[0], 'y': b[1], 'width': b[2] - b[0], 'height': b[3] - b[1]}]):
        x0, y0 = m['x'], m['y']
        x1, y1 = x0 + m['width'], y0 + m['height']
        rect = None
        if side == 'right' and x1 == b[2]:
            lo, hi = max(y0, pr[1]), min(y1, pr[3])
            if hi > lo:
                rect = (x1 - 1, lo, x1, hi)
        elif side == 'left' and x0 == b[0]:
            lo, hi = max(y0, pr[1]), min(y1, pr[3])
            if hi > lo:
                rect = (x0, lo, x0 + 1, hi)
        elif side == 'bottom' and y1 == b[3]:
            lo, hi = max(x0, pr[0]), min(x1, pr[2])
            if hi > lo:
                rect = (lo, y1 - 1, hi, y1)
        elif side == 'top' and y0 == b[1]:
            lo, hi = max(x0, pr[0]), min(x1, pr[2])
            if hi > lo:
                rect = (lo, y0, hi, y0 + 1)
        if rect:
            out.append({'id': '%s-%d' % (side, i), 'x0': rect[0], 'y0': rect[1], 'x1': rect[2], 'y1': rect[3]})
    return out


def entry_point(x, y, monitors, peer_size, layout, inset=ENTRY_INSET):
    """Map a pointer position on this machine's edge to where it appears on the peer.

    Returned coordinates are relative to the peer's screen origin (its bounding box's
    top-left); the peer adds its own origin before warping.
    """
    b = bounds(monitors)
    pr = peer_rect(b, peer_size, layout)
    pw, ph = peer_size
    side = layout['side']
    if side == 'right':
        px, py = inset, y - pr[1]
    elif side == 'left':
        px, py = pw - 1 - inset, y - pr[1]
    elif side == 'bottom':
        px, py = x - pr[0], inset
    else:
        px, py = x - pr[0], ph - 1 - inset
    px = max(0, min(pw - 1, px))
    py = max(0, min(ph - 1, py))
    return int(px), int(py)


def snap(my_size, peer_size, px, py, min_overlap=None):
    """Snap a dragged peer rectangle (top-left at px, py, relative to my top-left) to the
    closest edge of my screen. Returns a layout dict."""
    W, H = my_size
    w, h = peer_size
    if min_overlap is None:
        min_overlap = max(1, min(W, H, w, h) // 6)

    def clamp(v, lo, hi):
        return max(lo, min(hi, v))

    cands = []
    oy = clamp(py, min_overlap - h, H - min_overlap)
    ox = clamp(px, min_overlap - w, W - min_overlap)
    cands.append(({'side': 'right', 'offset': oy}, (W, oy)))
    cands.append(({'side': 'left', 'offset': oy}, (-w, oy)))
    cands.append(({'side': 'bottom', 'offset': ox}, (ox, H)))
    cands.append(({'side': 'top', 'offset': ox}, (ox, -h)))
    best = min(cands, key=lambda c: (c[1][0] - px) ** 2 + (c[1][1] - py) ** 2)
    return {'side': best[0]['side'], 'offset': int(best[0]['offset'])}


def peer_origin(my_size, peer_size, layout):
    """Top-left of the peer rectangle relative to my top-left (for drawing)."""
    r = peer_rect((0, 0, my_size[0], my_size[1]), peer_size, layout)
    return r[0], r[1]
