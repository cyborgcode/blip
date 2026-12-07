"""Headphones follow the cursor.

One machine (the "hub") has the headphones. When the cursor is on the *other* machine,
that machine's sound is redirected into a virtual sink, captured, and streamed to the
hub, which plays it into the headphones and mutes its own apps. When the cursor comes
back, everything is restored.

Uses pactl/parec/pacat, which work on both PulseAudio and PipeWire (pipewire-pulse).
"""

import json
import logging
import shutil
import subprocess
import threading

log = logging.getLogger('linkdesk.audio')

RATE, CHANNELS = 48000, 2
CHUNK = RATE * CHANNELS * 2 // 50          # 20 ms of s16le
SEND_SINK = 'linkdesk_send'
STREAM_TAG = 'linkdesk.stream'


def available():
    return all(shutil.which(x) for x in ('pactl', 'parec', 'pacat'))


def pactl(*args, check=False):
    r = subprocess.run(['pactl', *args], capture_output=True, text=True, timeout=5)
    if check and r.returncode != 0:
        raise RuntimeError('pactl %s: %s' % (' '.join(args), r.stderr.strip()))
    return r.stdout.strip()


def pactl_json(*args):
    out = pactl('-f', 'json', *args)
    try:
        return json.loads(out or '[]')
    except ValueError:
        return []


def _sink_index(name):
    for s in pactl_json('list', 'sinks'):
        if s.get('name') == name:
            return s.get('index')
    return None


def cleanup_leftovers():
    """Remove a virtual sink left behind by a crash."""
    for m in pactl_json('list', 'modules'):
        if m.get('name') == 'module-null-sink' and ('sink_name=%s' % SEND_SINK) in (m.get('argument') or ''):
            pactl('unload-module', str(m.get('index')))


class Streamer:
    """Runs on the machine without headphones while it has the cursor."""

    def __init__(self, connect_fn):
        self.connect_fn = connect_fn       # () -> net.Connection for the audio channel
        self._cv = threading.Condition()
        self._want = False
        self._proc = None
        self._thread = threading.Thread(target=self._loop, name='ld-audio-send', daemon=True)
        self._thread.start()

    def set_active(self, active):
        with self._cv:
            self._want = active
            self._cv.notify_all()
            if not active and self._proc:
                self._proc.kill()   # unblocks the capture read right away

    def _loop(self):
        while True:
            with self._cv:
                while not self._want:
                    self._cv.wait()
            try:
                self._run_once()
            except Exception as e:
                log.warning('audio stream stopped: %s', e)
                with self._cv:
                    if self._want:
                        self._cv.wait(timeout=3)   # retry later

    def _run_once(self):
        prev = pactl('get-default-sink')
        module = None
        proc = None
        conn = None
        try:
            cleanup_leftovers()
            module = pactl('load-module', 'module-null-sink', 'sink_name=%s' % SEND_SINK,
                           'sink_properties=device.description=LinkDesk-Headphones', check=True)
            idx = _sink_index(SEND_SINK)
            pactl('set-default-sink', SEND_SINK)
            for si in pactl_json('list', 'sink-inputs'):
                if si.get('sink') != idx:
                    pactl('move-sink-input', str(si['index']), SEND_SINK)
            conn = self.connect_fn()
            proc = subprocess.Popen(['parec', '-d', SEND_SINK + '.monitor', '--raw', '--format=s16le',
                                     '--rate=%d' % RATE, '--channels=%d' % CHANNELS, '--latency-msec=20',
                                     '--client-name=LinkDesk'],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            with self._cv:
                self._proc = proc
            log.info('sending this machine\'s sound to the headphones')
            while True:
                with self._cv:
                    if not self._want:
                        break
                if conn.closed:
                    raise ConnectionError(conn.close_reason or 'audio connection closed')
                chunk = proc.stdout.read1(CHUNK)
                if not chunk:
                    with self._cv:
                        if not self._want:
                            break
                    raise RuntimeError('parec exited')
                conn.send_audio(chunk)
        finally:
            with self._cv:
                self._proc = None
            if proc:
                proc.kill()
                proc.wait()
            if conn:
                conn.close('audio stopped')
            if module:
                restore = prev if prev and prev != SEND_SINK else None
                if restore:
                    pactl('set-default-sink', restore)
                    idx = _sink_index(SEND_SINK)
                    for si in pactl_json('list', 'sink-inputs'):
                        if si.get('sink') == idx:
                            pactl('move-sink-input', str(si['index']), restore)
                pactl('unload-module', module)
            log.info('sound back on this machine\'s own output')


class Receiver:
    """Runs on the machine with the headphones."""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc = None
        self._muted = set()
        self._stop = threading.Event()
        self._muter = None

    def start(self, peer_name):
        with self._lock:
            self._stop_locked()
            self._proc = subprocess.Popen(
                ['pacat', '--playback', '--raw', '--format=s16le', '--rate=%d' % RATE,
                 '--channels=%d' % CHANNELS, '--latency-msec=60', '--client-name=LinkDesk',
                 '--stream-name=Sound from %s' % peer_name, '--property=%s=1' % STREAM_TAG],
                stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self._stop = threading.Event()
            self._muter = threading.Thread(target=self._mute_loop, args=(self._stop,), daemon=True)
            self._muter.start()
        log.info('playing sound from %s; muting local apps', peer_name)

    def write(self, chunk):
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.stdin.write(chunk)
                proc.stdin.flush()
            except (BrokenPipeError, ValueError):
                pass

    def stop(self):
        with self._lock:
            self._stop_locked()

    def _stop_locked(self):
        self._stop.set()
        if self._proc:
            try:
                self._proc.stdin.close()
            except Exception:
                pass
            self._proc.kill()
            self._proc.wait()
            self._proc = None
            log.info('remote sound stopped; local apps unmuted')
        if self._muter:
            self._muter.join(timeout=3)
            self._muter = None
        self._unmute_all()

    def _mute_loop(self, stop):
        while not stop.is_set():
            for si in pactl_json('list', 'sink-inputs'):
                props = si.get('properties') or {}
                if props.get(STREAM_TAG) == '1' or props.get('application.name') == 'LinkDesk':
                    continue
                if not si.get('mute') and si['index'] not in self._muted:
                    pactl('set-sink-input-mute', str(si['index']), '1')
                    self._muted.add(si['index'])
            stop.wait(1.0)

    def _unmute_all(self):
        for idx in list(self._muted):
            pactl('set-sink-input-mute', str(idx), '0')
        self._muted.clear()
