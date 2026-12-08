"""Live fan-out to SSE viewers, and who is online.

Movers never touch a viewer. A move appends one small dict to a pending list (under a lock
held for an append). A broadcaster thread ticks ~5 times a second: when something changed it
serialises ONE frame of bytes (the new move events, or a state snapshot when more than 20
moves arrived since the last tick) and bumps a generation number.

One fan-out thread then writes that frame to every viewer with non-blocking send(): the
next frame's bytes to a viewer that is current, the frame's state snapshot to a viewer that
missed a generation, the rest of a half-written frame first to a viewer whose socket was
full. A viewer's own request thread only sends the opening snapshot and then sleeps until
the fan-out lets it go, so a tick costs one serialisation and one send() per viewer, all in
one thread: no per-viewer wake-ups competing with movers for the GIL.
"""

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import selectors
import socket
import threading
import time

log = logging.getLogger("hanoi")

COALESCE_AFTER = 20  # more new moves than this in one tick -> one state snapshot instead


def sse(event, data) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


class Frame:
    """What every viewer writes for one generation. The snapshot is rendered at most once."""

    def __init__(self, gen, data, snap, render, snapshot=None, move_offsets=(), moves_end=0):
        self.gen = gen
        self.data = data          # bytes to send to a viewer that saw generation gen - 1
        self.snap = snap          # tower snapshot as of this frame
        self.move_offsets = move_offsets  # (move number, byte offset) of each move event in data
        self._moves_end = moves_end       # where the move events end (a viewers event may follow)
        self._render = render
        self._snapshot = snapshot
        self._lock = threading.Lock()

    def data_after(self, known_move) -> bytes:
        """This frame's bytes minus the move events a viewer already has (its opening state
        may be newer than the previous frame). Never cuts inside an event."""
        for move, offset in self.move_offsets:
            if move > known_move:
                return self.data[offset:]
        if self.move_offsets:  # every move is known: only what follows them (a viewers event)
            return self.data[self._moves_end:]
        return self.data

    def snapshot(self) -> bytes:
        """`event: state` as of this frame, for new viewers and viewers that fell behind."""
        if self._snapshot is None:
            with self._lock:
                if self._snapshot is None:
                    self._snapshot = sse("state", self._render(self.snap))
        return self._snapshot


class Broadcaster:
    def __init__(self, snap, render_state, online):
        self.render_state = render_state   # snap -> state dict
        self.online = online               # () -> {"web", "api", "mcp"}
        self.pending_lock = threading.Lock()
        self.pending = []
        self.snap = snap
        self.cond = threading.Condition()
        self.frame = Frame(0, b"", snap, render_state)
        self._last_online = None

    def publish_move(self, snap, event):
        """Called by the mover after commit: O(1), no I/O, no per-viewer work."""
        with self.pending_lock:
            self.snap = snap
            self.pending.append(event)

    def tick(self) -> bool:
        """Build and publish the next frame if anything changed. Returns whether it did."""
        with self.pending_lock:
            events, self.pending = self.pending, []
            snap = self.snap
        online = self.online()
        online_changed = online != self._last_online
        if not events and not online_changed:
            return False
        self._last_online = online
        snapshot, offsets, moves_end = None, [], 0
        if len(events) > COALESCE_AFTER:
            data = snapshot = sse("state", self.render_state(snap))
        else:
            parts = []
            for e in events:
                offsets.append((e["move"], moves_end))
                parts.append(sse("move", dict(e, viewers=online["web"])))
                moves_end += len(parts[-1])
            if online_changed:
                parts.append(sse("viewers", {"viewers": online["web"], "online": online}))
            data = b"".join(parts)
        frame = Frame(self.frame.gen + 1, data, snap, self.render_state, snapshot, offsets, moves_end)
        with self.cond:
            self.frame = frame
            self.cond.notify_all()
        return True

    def opening(self):
        """(generation, snapshot) for a new viewer: the latest COMMITTED state, not the last frame's.

        Read under the movers' lock, so every move in that snapshot is either in a frame up to
        that generation or still pending for the next one, where data_after() skips it.
        """
        with self.pending_lock:
            return self.frame.gen, self.snap

    def current(self) -> Frame:
        return self.frame

    def wait(self, gen, timeout) -> Frame:
        """The newest frame once it is newer than `gen`, or the current one after `timeout`."""
        with self.cond:
            self.cond.wait_for(lambda: self.frame.gen != gen, timeout)
            return self.frame

    def wake_all(self):
        with self.cond:
            self.cond.notify_all()

    def run(self, closed, interval, every_tick=None):
        while not closed.wait(interval):
            try:
                if every_tick:
                    every_tick()
                self.tick()
            except Exception:
                log.exception("broadcaster tick")
        self.wake_all()


class _Conn:
    __slots__ = ("sock", "gen", "known", "done", "remainder", "last_write", "stalled_since")

    def __init__(self, sock, gen, known):
        self.sock, self.gen, self.known, self.done = sock, gen, known, threading.Event()
        self.remainder, self.last_write, self.stalled_since = b"", time.monotonic(), None


class Fanout:
    """Writes the broadcaster's frames to every attached viewer socket from one thread."""

    def __init__(self, broadcaster, heartbeat=15.0, stall_timeout=60.0):
        self.broadcaster = broadcaster
        self.heartbeat = heartbeat          # seconds of silence before a ": ping" comment
        self.stall_timeout = stall_timeout  # a viewer that accepts no bytes this long is dropped
        self.selector = selectors.DefaultSelector()  # epoll/kqueue: no FD_SETSIZE limit
        self.lock = threading.Lock()
        self.joining = []
        self.conns = {}

    def attach(self, sock, gen, known_move) -> threading.Event:
        """Hand over a viewer that is at frame `gen` and has seen moves up to `known_move`.

        The returned Event is set when the viewer is done.
        """
        sock.setblocking(False)
        conn = _Conn(sock, gen, known_move)
        with self.lock:
            self.joining.append(conn)
        return conn.done

    def run(self, closed):
        gen = self.broadcaster.current().gen
        while not closed.is_set():
            try:
                frame = self.broadcaster.wait(gen, timeout=0.5)
                self._adopt()
                self._drop_hung_up()
                now = time.monotonic()
                for conn in list(self.conns.values()):
                    self._service(conn, frame, now)
                gen = frame.gen
            except Exception:
                log.exception("fan-out")
        self._adopt()
        for conn in list(self.conns.values()):
            self._drop(conn)

    def _adopt(self):
        with self.lock:
            joining, self.joining = self.joining, []
        for conn in joining:
            try:
                self.conns[conn.sock.fileno()] = conn
                self.selector.register(conn.sock, selectors.EVENT_READ, conn)
            except (OSError, ValueError, KeyError):
                # The socket died between accept and adoption: release its thread and
                # slot now, and keep adopting the others.
                self._drop(conn)

    def _drop_hung_up(self):
        """An EventSource never sends after its request: readable means EOF, reset or junk."""
        for key, _ in self.selector.select(0):
            conn = key.data
            try:
                hung_up = conn.sock.recv(1, socket.MSG_PEEK) == b""
            except BlockingIOError:
                hung_up = False
            except OSError:
                hung_up = True
            if hung_up:
                self._drop(conn)

    def _service(self, conn, frame, now):
        if conn.remainder:
            self._send(conn, conn.remainder, now)
            if conn.remainder:
                if now - conn.stalled_since > self.stall_timeout:
                    self._drop(conn)
                return
        if conn.gen != frame.gen:
            data = frame.data_after(conn.known) if conn.gen == frame.gen - 1 else frame.snapshot()
            conn.gen, conn.known = frame.gen, max(conn.known, frame.snap[0])
            if not data:
                return
        elif now - conn.last_write >= self.heartbeat:
            data = b": ping\n\n"
        else:
            return
        self._send(conn, data, now)

    def _send(self, conn, data, now):
        try:
            sent = conn.sock.send(data)
        except BlockingIOError:
            sent = 0
        except OSError:
            return self._drop(conn)
        conn.remainder = data[sent:]  # finish this frame before any other, or the stream breaks
        if sent:
            conn.last_write = now
        if conn.remainder and conn.stalled_since is None:
            conn.stalled_since = now
        elif not conn.remainder:
            conn.stalled_since = None

    def _drop(self, conn):
        try:
            self.conns.pop(conn.sock.fileno(), None)
            self.selector.unregister(conn.sock)
        except (OSError, ValueError, KeyError):
            pass  # never registered, or the socket is already closed
        finally:
            conn.done.set()  # the request thread returns and socketserver closes the socket


class Presence:
    """Distinct clients per door seen within the last `window` seconds.

    A client is a keyed hash of its address (IPv6: of its /64, which one subscriber usually
    owns whole) under a random per-process key that is never configurable, exposed or
    stored: addresses are not kept as plain text, and the key dies with the process. Counting is O(1); expiry happens in
    prune(), which only the broadcaster calls. At most MAX_CLIENTS per door are tracked:
    beyond that the count saturates instead of the dict growing.
    """

    MAX_CLIENTS = 200_000

    def __init__(self, window, clock=time.monotonic):
        self.window = window
        self.clock = clock
        self.lock = threading.Lock()
        self.last_seen = {"api": {}, "mcp": {}}
        self.overflow = {"api": 0, "mcp": 0}
        self._key = os.urandom(32)

    def _client(self, address):
        try:
            ip = ipaddress.ip_address(address)
            if ip.version == 6 and not ip.ipv4_mapped:
                address = str(ipaddress.ip_network(f"{ip}/64", strict=False).network_address)
        except ValueError:
            pass
        return hmac.new(self._key, address.encode(), hashlib.sha256).digest()[:16]

    def seen(self, door, address):
        client = self._client(address)
        with self.lock:
            clients = self.last_seen[door]
            if client in clients or len(clients) < self.MAX_CLIENTS:
                clients[client] = self.clock()
            else:
                self.overflow[door] += 1

    def counts(self):
        with self.lock:
            return {door: len(clients) for door, clients in self.last_seen.items()}

    def prune(self):
        cutoff = self.clock() - self.window
        with self.lock:
            for door, clients in self.last_seen.items():
                for client in [c for c, t in clients.items() if t <= cutoff]:
                    del clients[client]
                if self.overflow[door]:
                    log.warning("presence: %d %s sightings over the %d-client cap were not counted",
                                self.overflow[door], door, self.MAX_CLIENTS)
                    self.overflow[door] = 0
