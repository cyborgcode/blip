"""Encrypted, framed connections between the two machines, plus LAN discovery.

Transport: TCP + TLS 1.2 with a pre-shared key derived from the pairing code
(ECDHE-PSK-CHACHA20-POLY1305). A machine without the code cannot connect, read
keystrokes, or inject input.

TLS runs on an ssl.SSLObject over memory BIOs with one lock, so a reader thread and
a writer thread can share a connection safely.
"""

import json
import logging
import queue
import select
import socket
import ssl
import struct
import subprocess
import threading
import time

log = logging.getLogger('blip.net')

PSK_IDENTITY = 'blip-v1'
CIPHERS = 'ECDHE-PSK-CHACHA20-POLY1305'
IDLE_TIMEOUT = 6.0      # no bytes for this long = peer is gone (pings are every 1s)
PING_INTERVAL = 1.0

KIND_JSON = 1
KIND_EVENTS = 2
KIND_AUDIO = 3
KIND_CLIP = 4

_HDR = struct.Struct('!IB')
_EV_COUNT = struct.Struct('!H')
_EV = struct.Struct('!Bidd')     # type, code, a, b (see the shell helper's event list)
MAX_FRAME = 20 * 1024 * 1024
MAX_CLIP = 16 * 1024 * 1024


def psk_supported():
    return hasattr(ssl.SSLContext, 'set_psk_client_callback')


def _base_ctx(proto):
    ctx = ssl.SSLContext(proto)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_ciphers(CIPHERS)
    return ctx


def server_context(psk):
    ctx = _base_ctx(ssl.PROTOCOL_TLS_SERVER)
    ctx.set_psk_server_callback(lambda identity: psk if identity == PSK_IDENTITY else b'')
    return ctx


def client_context(psk):
    ctx = _base_ctx(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.set_psk_client_callback(lambda hint: (PSK_IDENTITY, psk))
    return ctx


class TLSChannel:
    def __init__(self, sock, ctx, server_side):
        self.sock = sock
        self._in = ssl.MemoryBIO()
        self._out = ssl.MemoryBIO()
        self._obj = ctx.wrap_bio(self._in, self._out, server_side=server_side)
        self._lock = threading.Lock()

    def _flush(self):
        data = self._out.read()
        if data:
            self.sock.sendall(data)

    def handshake(self, timeout=8.0):
        self.sock.settimeout(timeout)
        while True:
            with self._lock:
                try:
                    self._obj.do_handshake()
                    done = True
                except ssl.SSLWantReadError:
                    done = False
                self._flush()
            if done:
                break
            data = self.sock.recv(65536)
            if not data:
                raise ConnectionError('connection closed during handshake (wrong pairing code?)')
            with self._lock:
                self._in.write(data)
        self.sock.settimeout(IDLE_TIMEOUT)

    def send(self, data):
        with self._lock:
            self._obj.write(data)
            self._flush()

    def recv(self):
        while True:
            with self._lock:
                try:
                    data = self._obj.read(65536)
                    self._flush()
                    if data:
                        return data
                except ssl.SSLWantReadError:
                    self._flush()
                except ssl.SSLZeroReturnError:
                    return b''
            raw = self.sock.recv(65536)
            if not raw:
                return b''
            with self._lock:
                self._in.write(raw)

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def encode_events(events):
    return _EV_COUNT.pack(len(events)) + b''.join(
        _EV.pack(int(t), int(c), float(a), float(b)) for t, c, a, b in events)


def decode_events(payload):
    (n,) = _EV_COUNT.unpack_from(payload, 0)
    return [_EV.unpack_from(payload, _EV_COUNT.size + i * _EV.size) for i in range(n)]


def encode_clip(mime, data):
    m = mime.encode()
    return bytes([len(m)]) + m + bytes(data)


def decode_clip(payload):
    n = payload[0]
    return payload[1:1 + n].decode(), payload[1 + n:]


class Connection:
    """A framed message connection. Callbacks run on the reader thread."""

    def __init__(self, channel, peer_addr, on_message, on_close, queue_size=4096, drop_when_full=False):
        self.channel = channel
        self.peer_addr = peer_addr
        self.on_message = on_message
        self.on_close = on_close
        self.hello = None
        self._q = queue.Queue(maxsize=queue_size)
        self._drop = drop_when_full
        self._closed = threading.Event()
        self._close_lock = threading.Lock()
        self.close_reason = None

    @property
    def closed(self):
        return self._closed.is_set()

    def start(self):
        threading.Thread(target=self._reader, name='blip-read', daemon=True).start()
        threading.Thread(target=self._writer, name='blip-write', daemon=True).start()

    # --- sending -------------------------------------------------------
    def _enqueue(self, kind, payload):
        if self._closed.is_set():
            return
        try:
            self._q.put_nowait(_HDR.pack(len(payload) + 1, kind) + payload)
        except queue.Full:
            if self._drop:
                try:
                    self._q.get_nowait()
                    self._q.put_nowait(_HDR.pack(len(payload) + 1, kind) + payload)
                except (queue.Empty, queue.Full):
                    pass
            else:
                self.close('send queue overflow (network stalled)')

    def send_json(self, obj):
        self._enqueue(KIND_JSON, json.dumps(obj, separators=(',', ':')).encode())

    def send_events(self, events):
        self._enqueue(KIND_EVENTS, encode_events(events))

    def send_audio(self, chunk):
        self._enqueue(KIND_AUDIO, chunk)

    def _writer(self):
        last = time.monotonic()
        try:
            while not self._closed.is_set():
                try:
                    frame = self._q.get(timeout=PING_INTERVAL)
                except queue.Empty:
                    frame = None
                if frame is None or time.monotonic() - last >= PING_INTERVAL:
                    ping = json.dumps({'t': 'ping'}).encode()
                    self.channel.send(_HDR.pack(len(ping) + 1, KIND_JSON) + ping)
                    last = time.monotonic()
                if frame is not None:
                    # Coalesce whatever is already queued into one TLS record.
                    parts = [frame]
                    size = len(frame)
                    while size < 65536:
                        try:
                            nxt = self._q.get_nowait()
                        except queue.Empty:
                            break
                        parts.append(nxt)
                        size += len(nxt)
                    self.channel.send(b''.join(parts))
                    last = time.monotonic()
        except (OSError, ssl.SSLError, ValueError) as e:
            self.close('send failed: %s' % e)

    # --- receiving -----------------------------------------------------
    def _reader(self):
        buf = bytearray()
        try:
            while not self._closed.is_set():
                data = self.channel.recv()
                if not data:
                    self.close('peer closed the connection')
                    return
                buf.extend(data)
                while len(buf) >= _HDR.size:
                    length, kind = _HDR.unpack_from(buf, 0)
                    if length < 1 or length > MAX_FRAME:
                        raise ValueError('bad frame length %d' % length)
                    if len(buf) < 4 + length:
                        break
                    payload = bytes(buf[5:4 + length])
                    del buf[:4 + length]
                    self._dispatch(kind, payload)
        except socket.timeout:
            self.close('peer stopped responding')
        except (OSError, ssl.SSLError, ValueError, struct.error) as e:
            self.close('receive failed: %s' % e)

    def _dispatch(self, kind, payload):
        if kind == KIND_JSON:
            msg = json.loads(payload)
            if msg.get('t') == 'ping':
                return
            self.on_message(self, 'json', msg)
        elif kind == KIND_EVENTS:
            self.on_message(self, 'events', decode_events(payload))
        elif kind == KIND_AUDIO:
            self.on_message(self, 'audio', payload)
        elif kind == KIND_CLIP:
            self.on_message(self, 'clip', decode_clip(payload))

    def close(self, reason='closed'):
        with self._close_lock:
            if self._closed.is_set():
                return
            self.close_reason = reason
            self._closed.set()
        self.channel.close()
        try:
            self.on_close(self, reason)
        except Exception:
            log.exception('close handler failed')


def _hello_exchange(channel, my_hello, server_side):
    """Send our hello, read theirs. Runs before the reader thread starts."""
    payload = json.dumps(my_hello).encode()
    channel.send(_HDR.pack(len(payload) + 1, KIND_JSON) + payload)
    buf = bytearray()
    while True:
        data = channel.recv()
        if not data:
            raise ConnectionError('closed before hello')
        buf.extend(data)
        if len(buf) >= _HDR.size:
            length, kind = _HDR.unpack_from(buf, 0)
            if length > 65536:
                raise ValueError('hello too large')
            if len(buf) >= 4 + length:
                hello = json.loads(bytes(buf[5:4 + length]))
                if hello.get('t') != 'hello':
                    raise ValueError('expected hello')
                rest = bytes(buf[4 + length:])
                return hello, rest


def send_frame(channel, kind, payload):
    channel.send(_HDR.pack(len(payload) + 1, kind) + payload)


def recv_frame(channel, limit=MAX_FRAME):
    """Read exactly one frame from a channel (used for one-shot connections)."""
    buf = bytearray()
    while True:
        if len(buf) >= _HDR.size:
            length, kind = _HDR.unpack_from(buf, 0)
            if length < 1 or length > limit:
                raise ValueError('bad frame length %d' % length)
            if len(buf) >= 4 + length:
                return kind, bytes(buf[5:4 + length])
        data = channel.recv()
        if not data:
            raise ConnectionError('closed before the frame arrived')
        buf.extend(data)


class _PrefixedChannel:
    """Feeds bytes read past the hello back to the reader."""

    def __init__(self, channel, prefix):
        self._ch = channel
        self._prefix = prefix

    def recv(self):
        if self._prefix:
            p, self._prefix = self._prefix, b''
            return p
        return self._ch.recv()

    def send(self, data):
        self._ch.send(data)

    def close(self):
        self._ch.close()


def connect(host, port, psk, my_hello, timeout=4.0):
    """Dial a peer. Returns (channel, their_hello, leftover) or raises."""
    sock = socket.create_connection((host, port), timeout=timeout)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    ch = TLSChannel(sock, client_context(psk), server_side=False)
    try:
        ch.handshake()
        hello, rest = _hello_exchange(ch, my_hello, server_side=False)
    except Exception:
        ch.close()
        raise
    return _PrefixedChannel(ch, rest), hello


class Server(threading.Thread):
    """Accepts connections; on_accept(channel, hello, addr) decides what to do."""

    def __init__(self, port, psk, make_hello, on_accept):
        super().__init__(name='blip-server', daemon=True)
        self.port = port
        self.psk = psk
        self.make_hello = make_hello
        self.on_accept = on_accept
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(('0.0.0.0', port))
        self.sock.listen(8)

    def run(self):
        ctx = server_context(self.psk)
        while True:
            try:
                s, addr = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(ctx, s, addr), daemon=True).start()

    def _handle(self, ctx, s, addr):
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        ch = TLSChannel(s, ctx, server_side=True)
        try:
            ch.handshake()
            # Read their hello first so ours can depend on the channel type.
            buf = bytearray()
            while True:
                data = ch.recv()
                if not data:
                    raise ConnectionError('closed before hello')
                buf.extend(data)
                if len(buf) >= 5:
                    length, _ = _HDR.unpack_from(buf, 0)
                    if length > 65536:
                        raise ValueError('hello too large')
                    if len(buf) >= 4 + length:
                        break
            hello = json.loads(bytes(buf[5:4 + length]))
            rest = bytes(buf[4 + length:])
            mine = json.dumps(self.make_hello(hello.get('channel', 'control'))).encode()
            ch.send(_HDR.pack(len(mine) + 1, KIND_JSON) + mine)
        except Exception as e:
            log.warning('rejected connection from %s: %s', addr[0], e)
            ch.close()
            return
        self.on_accept(_PrefixedChannel(ch, rest), hello, addr)

    def stop(self):
        try:
            self.sock.close()
        except OSError:
            pass


def _broadcast_addrs():
    addrs = {'255.255.255.255'}
    try:
        out = subprocess.run(['ip', '-j', '-4', 'addr'], capture_output=True, text=True, timeout=2).stdout
        for iface in json.loads(out or '[]'):
            if iface.get('ifname') == 'lo' or iface.get('ifname', '').startswith(('docker', 'br-', 'veth', 'virbr')):
                continue
            for a in iface.get('addr_info', []):
                if a.get('broadcast'):
                    addrs.add(a['broadcast'])
    except Exception:
        pass
    return sorted(addrs)


def local_ips():
    ips = set()
    try:
        out = subprocess.run(['ip', '-j', '-4', 'addr'], capture_output=True, text=True, timeout=2).stdout
        for iface in json.loads(out or '[]'):
            for a in iface.get('addr_info', []):
                ips.add(a.get('local'))
    except Exception:
        pass
    return ips


class Discovery(threading.Thread):
    """Announces this machine on the LAN and reports peers with the same pairing."""

    def __init__(self, port, group, node_id, name, service_port, on_peer, interval=2.0):
        super().__init__(name='blip-discovery', daemon=True)
        self.port = port
        self.group = group
        self.node_id = node_id
        self.name = name
        self.service_port = service_port
        self.on_peer = on_peer
        self.interval = interval
        self._stop = threading.Event()

    def run(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            s.bind(('0.0.0.0', self.port))
        except OSError as e:
            log.warning('discovery disabled (cannot bind UDP %d: %s)', self.port, e)
            return
        beacon = json.dumps({'blip': 1, 'group': self.group, 'node': self.node_id,
                             'name': self.name, 'port': self.service_port}).encode()
        next_send = 0.0
        targets = _broadcast_addrs()
        refresh = time.monotonic() + 30
        while not self._stop.is_set():
            now = time.monotonic()
            if now >= next_send:
                for addr in targets:
                    try:
                        s.sendto(beacon, (addr, self.port))
                    except OSError:
                        pass
                next_send = now + self.interval
            if now >= refresh:
                targets = _broadcast_addrs()
                refresh = now + 30
            r, _, _ = select.select([s], [], [], max(0.05, next_send - time.monotonic()))
            if not r:
                continue
            try:
                data, addr = s.recvfrom(2048)
                msg = json.loads(data)
            except (OSError, ValueError):
                continue
            if msg.get('blip') != 1 or msg.get('group') != self.group or msg.get('node') == self.node_id:
                continue
            self.on_peer(addr[0], int(msg.get('port', 0)), msg.get('node'), msg.get('name'))
        s.close()

    def stop(self):
        self._stop.set()
