"""The Tower: one shared 64-disk Tower of Hanoi over HTTP, SSE and MCP.

Python 3 standard library only. One process, one lock around read-check-write,
SQLite commit before any broadcast or response. See SPEC.md for the contract.
"""

import json
import logging
import os
import select
import signal
import socket
import sqlite3
import sys
import threading
import time
import urllib.parse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import tower

log = logging.getLogger("hanoi")

PUBLIC_ORIGIN = "https://hanoi.keepanchored.com"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
MAX_BODY = 4096
HEARTBEAT_SECONDS = 15.0
SSE_SNDBUF = 8192
COALESCE_AFTER = 20  # a viewer more than this many events behind gets one snapshot instead
MCP_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DOORS = ("web", "api", "mcp")
ERROR_STATUS = {"finished": 409, "stale": 409, "not_next": 409, "illegal": 422}


class BadRequest(Exception):
    pass


def parse_move_args(obj):
    """Validate a move request body (already JSON-decoded). Returns (src, dst, expect)."""
    if obj is None:
        obj = {}
    if not isinstance(obj, dict):
        raise BadRequest("Body must be a JSON object, e.g. {} or {\"from\":\"A\",\"to\":\"C\"}.")
    src, dst, expect = obj.get("from"), obj.get("to"), obj.get("expect")
    if (src is None) != (dst is None):
        raise BadRequest("Send both \"from\" and \"to\", or neither to make the next move.")
    if src is not None:
        src, dst = _peg(src), _peg(dst)
    if expect is not None and (isinstance(expect, bool) or not isinstance(expect, int) or expect < 1):
        raise BadRequest("\"expect\" must be a positive integer: the move number you believe is next.")
    return src, dst, expect


def _peg(value):
    if isinstance(value, str) and value.upper() in tower.PEGS:
        return value.upper()
    raise BadRequest(f"Unknown peg {value!r}: pegs are \"A\", \"B\" and \"C\".")


def origin_allowed(origin):
    """MCP DNS-rebinding guard: only our public origin or a localhost origin."""
    if origin == PUBLIC_ORIGIN:
        return True
    try:
        parts = urllib.parse.urlsplit(origin)
        return parts.scheme in ("http", "https") and parts.hostname in LOCAL_HOSTS
    except ValueError:
        return False


# ---------------------------------------------------------------- persistence

class Store:
    """One SQLite row. Every column is decimal TEXT: n and the counters can pass 2^63."""

    def __init__(self, path):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS tower (id INTEGER PRIMARY KEY CHECK (id = 1),"
            " move TEXT NOT NULL, by_web TEXT NOT NULL, by_api TEXT NOT NULL, by_mcp TEXT NOT NULL)")
        self.conn.execute("INSERT OR IGNORE INTO tower VALUES (1, '0', '0', '0', '0')")
        self.conn.commit()

    def load(self):
        row = self.conn.execute("SELECT move, by_web, by_api, by_mcp FROM tower WHERE id = 1").fetchone()
        return int(row[0]), dict(zip(DOORS, (int(v) for v in row[1:])))

    def save(self, n, by_door):
        try:
            self.conn.execute("UPDATE tower SET move = ?, by_web = ?, by_api = ?, by_mcp = ? WHERE id = 1",
                              (str(n), *(str(by_door[d]) for d in DOORS)))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def read_move_fresh(self):
        """A real read through a new read-only connection, for /healthz."""
        uri = "file:" + urllib.parse.quote(os.path.abspath(self.path)) + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            return int(conn.execute("SELECT move FROM tower WHERE id = 1").fetchone()[0])
        finally:
            conn.close()

    def close(self):
        self.conn.close()


# ---------------------------------------------------------------- live viewers

class Viewer:
    """One SSE client. The mover only appends here; it never waits on the socket."""

    def __init__(self):
        self.cond = threading.Condition()
        self.events = deque()
        self.behind = False  # True: dropped events, owe this client a snapshot

    def push(self, event, data):
        with self.cond:
            if self.behind:
                return
            if len(self.events) >= COALESCE_AFTER:
                self.events.clear()
                self.behind = True
            else:
                self.events.append((event, data))
            self.cond.notify()

    def take(self, timeout):
        """Wait up to `timeout` s; return (events, behind) and reset both."""
        with self.cond:
            if not self.events and not self.behind:
                self.cond.wait(timeout)
            events, behind = list(self.events), self.behind
            self.events.clear()
            self.behind = False
            return events, behind


class Presence:
    """Distinct client addresses per door seen within the last `window` seconds.

    In memory only: never persisted, never logged as a list. Expired entries are dropped
    on every count, so the dict holds at most the clients of one window.
    """

    def __init__(self, window, clock=time.monotonic):
        self.window = window
        self.clock = clock
        self.lock = threading.Lock()
        self.last_seen = {"api": {}, "mcp": {}}

    def seen(self, door, address):
        with self.lock:
            self.last_seen[door][address] = self.clock()

    def counts(self):
        cutoff = self.clock() - self.window
        with self.lock:
            for clients in self.last_seen.values():
                for address in [a for a, t in clients.items() if t <= cutoff]:
                    del clients[address]
            return {door: len(clients) for door, clients in self.last_seen.items()}


class Tower:
    def __init__(self, store, max_viewers=1000, online_window=300.0, clock=time.monotonic):
        self.store = store
        self.max_viewers = max_viewers
        self.lock = threading.Lock()          # serialises every move
        self.viewers_lock = threading.Lock()
        self.viewers = set()
        self.presence = Presence(online_window, clock)
        self.online_lock = threading.Lock()
        self._last_online = None
        self.closed = threading.Event()
        n, by_door = store.load()
        self._snap = (n, by_door)              # replaced, never mutated: lock-free consistent reads

    def online(self):
        return {"web": len(self.viewers), **self.presence.counts()}

    def state(self, snap=None):
        n, by_door = snap or self._snap
        nxt = tower.next_move(n)
        return {
            "disks": tower.DISKS,
            "move": n,
            "total_moves": str(tower.total_moves()),
            "finished": nxt is None,
            "pegs": tower.pegs(n),
            "next": nxt.as_dict() if nxt else None,
            "viewers": len(self.viewers),
            "by_door": dict(by_door),
            "online": self.online(),
        }

    def move(self, src, dst, expect, door):
        """Returns (http_status, payload)."""
        with self.lock:
            n, by_door = self._snap
            result = tower.decide(n, src, dst, expect)
            if isinstance(result, tower.Refusal):
                return ERROR_STATUS[result.code], {
                    "error": result.code, "message": result.message, "state": self.state()}
            new_by_door = dict(by_door, **{door: by_door[door] + 1})
            self.store.save(result.move, new_by_door)   # commit first ...
            self._snap = (result.move, new_by_door)
            snap = self._snap
            moved = result.as_dict()
            self._publish("move", dict(moved, door=door, viewers=len(self.viewers)))  # ... then broadcast, in order
        return 200, {"moved": moved, "state": self.state(snap)}

    def add_viewer(self):
        with self.viewers_lock:
            if len(self.viewers) >= self.max_viewers:
                return None
            viewer = Viewer()
            self.viewers.add(viewer)
        self.announce_online(skip=viewer)  # the newcomer learns the counts from its opening snapshot
        return viewer

    def remove_viewer(self, viewer):
        with self.viewers_lock:
            if viewer not in self.viewers:
                return
            self.viewers.discard(viewer)
        self.announce_online()

    def announce_online(self, skip=None):
        """Broadcast `viewers` when any online number changed since the last broadcast."""
        with self.online_lock:
            online = self.online()
            if online == self._last_online:
                return
            self._last_online = online
            self._publish("viewers", {"viewers": online["web"], "online": online}, skip)

    def run_online_ticker(self, interval):
        """api/mcp presence expires with time, not with events: re-check it periodically."""
        while not self.closed.wait(interval):
            try:
                self.announce_online()
            except Exception:
                log.exception("online ticker")

    def _publish(self, event, data, skip=None):
        with self.viewers_lock:
            viewers = [v for v in self.viewers if v is not skip]
        for viewer in viewers:
            viewer.push(event, data)


# ---------------------------------------------------------------- MCP

TOOLS = [
    {
        "name": "get_tower",
        "description": (
            "Read the one shared 64-disk Tower of Hanoi that everyone on the internet moves together. "
            "Returns the move count so far, the disks on each peg (bottom to top), and the legend's "
            "next move. Moving the whole tower takes 2^64-1 moves."),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"title": "Look at the tower", "readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "make_move",
        "description": (
            "Make a move on the one shared 64-disk Tower of Hanoi. Only the legend's next move (the "
            "optimal sequence) is ever accepted. Call with no arguments to make it: that always works "
            "unless the tower is finished. Optional: from+to to name the move yourself (refused as "
            "not_next if it is not the next move, illegal if it breaks the rules); expect = the move "
            "number you believe is next, refused as stale if someone moved first, so retries are safe."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "from": {"type": "string", "enum": list(tower.PEGS), "description": "Peg to take the top disk from."},
                "to": {"type": "string", "enum": list(tower.PEGS), "description": "Peg to put it on."},
                "expect": {"type": "integer", "minimum": 1, "description": "Move number you believe is next."},
            },
            "additionalProperties": False,
        },
        "annotations": {"title": "Make the next move", "readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": False},
    },
]

MCP_INSTRUCTIONS = (
    "One shared Tower of Hanoi with 64 disks; everyone moves the same tower. Use get_tower to look, "
    "make_move with no arguments to make the legend's next move.")


def _tool_result(obj, is_error=False):
    return {"content": [{"type": "text", "text": json.dumps(obj)}], "structuredContent": obj, "isError": is_error}


def mcp_dispatch(app, method, params):
    """Returns ("result", value) or ("error", (code, message))."""
    if method == "initialize":
        requested = params.get("protocolVersion")
        return "result", {
            "protocolVersion": requested if requested in MCP_VERSIONS else MCP_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "the-tower", "title": "The Tower", "version": "1.0.0"},
            "instructions": MCP_INSTRUCTIONS,
        }
    if method == "ping":
        return "result", {}
    if method == "tools/list":
        return "result", {"tools": TOOLS}
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments")
        if name == "get_tower":
            return "result", _tool_result(app.state())
        if name == "make_move":
            try:
                src, dst, expect = parse_move_args(args)
            except BadRequest as e:
                return "result", _tool_result({"error": "bad_request", "message": str(e)}, True)
            status, payload = app.move(src, dst, expect, "mcp")
            return "result", _tool_result(payload, status != 200)
        return "error", (-32602, f"Unknown tool: {name!r}")
    return "error", (-32601, f"Method not found: {method!r}")


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "TheTower/1"
    timeout = 60  # idle keep-alive connections and stalled SSE writes give up after this

    @property
    def app(self):
        return self.server.app

    # -- plumbing

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)

    def send_error(self, code, message=None, explain=None):
        """JSON instead of the stdlib HTML error page (malformed requests, etc.)."""
        self.close_connection = True
        try:
            self._json(code, {"error": "http_error", "message": message or "Request refused."})
        except OSError:
            pass

    def _json(self, status, obj, headers=()):
        body = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _empty(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_body(self):
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            self.close_connection = True
            raise BadRequest("Chunked bodies are not supported; send Content-Length.")
        raw = self.headers.get("Content-Length")
        if raw is None:
            return b""
        try:
            length = int(raw)
        except ValueError:
            length = -1
        if length < 0:
            self.close_connection = True
            raise BadRequest("Invalid Content-Length.")
        if length > MAX_BODY:
            self.close_connection = True  # the unread body would poison the keep-alive stream
            raise BadRequest(f"Body larger than {MAX_BODY} bytes.")
        return self.rfile.read(length)

    def _route(self, routes):
        path = urllib.parse.urlsplit(self.path).path
        try:
            handler = routes.get(path)
            if handler is not None:
                return handler()
            if path in KNOWN_PATHS:
                return self._json(405, {"error": "method_not_allowed",
                                        "message": f"{self.command} is not allowed on {path}."},
                                  [("Allow", KNOWN_PATHS[path])])
            if self.command in ("GET", "HEAD"):
                return self._static(path)
            return self._not_found()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            log.exception("unhandled error on %s %s", self.command, self.path)
            self.close_connection = True
            try:
                self._json(500, {"error": "internal", "message": "Something broke on our side; it is logged."})
            except Exception:
                pass

    def do_GET(self):
        self._route({"/api/state": self._get_state, "/api/events": self._events, "/api": self._describe,
                     "/healthz": self._healthz})

    def do_HEAD(self):
        self._route({"/api/state": self._get_state, "/api": self._describe, "/healthz": self._healthz})

    def do_POST(self):
        self._route({"/api/move": self._post_move, "/mcp": self._mcp})

    def do_PUT(self):
        self._route({})

    do_DELETE = do_PATCH = do_PUT

    def _not_found(self):
        self._json(404, {"error": "not_found", "message": "No such thing here. See /api."})

    # -- static files

    def _static(self, path):
        public = self.server.public_dir.resolve()
        rel = urllib.parse.unquote(path).lstrip("/") or "index.html"
        parts = rel.split("/")
        if "\x00" in rel or any(p.startswith(".") for p in parts):
            return self._not_found()
        target = (public / rel).resolve()
        if not target.is_relative_to(public) or not target.is_file():
            return self._not_found()
        body = target.read_bytes()
        ctype = STATIC_TYPES.get(target.suffix.lower(), "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    # -- API

    def client_address_for_presence(self):
        """The remote client: nginx's X-Real-IP only when the TCP peer is nginx on loopback."""
        peer = self.client_address[0]
        real_ip = self.headers.get("X-Real-IP", "").strip()
        if peer == "127.0.0.1" and real_ip:
            return real_ip[:64]
        return peer

    def _is_web(self):
        return self.headers.get("X-Door", "").strip().lower() == "web"

    def _note_api_client(self):
        if not self._is_web():
            self.app.presence.seen("api", self.client_address_for_presence())

    def _get_state(self):
        self._note_api_client()
        self._json(200, self.app.state())

    def _describe(self):
        self._json(200, API_DESCRIPTION)

    def _healthz(self):
        try:
            n = self.app.store.read_move_fresh()
        except Exception as e:
            log.error("healthz: database unreadable: %s", e)
            return self._json(503, {"ok": False, "message": "Database unreadable."})
        self._json(200, {"ok": True, "move": n})

    def _post_move(self):
        self._note_api_client()
        try:
            body = self._read_body()
            try:
                obj = json.loads(body) if body.strip() else None
            except ValueError:
                raise BadRequest("Body is not valid JSON.")
            src, dst, expect = parse_move_args(obj)
        except BadRequest as e:
            return self._json(400, {"error": "bad_request", "message": str(e)})
        door = "web" if self._is_web() else "api"
        status, payload = self.app.move(src, dst, expect, door)
        self._json(status, payload)

    # -- SSE

    def _events(self):
        viewer = self.app.add_viewer()
        if viewer is None:
            return self._json(503, {"error": "too_many_viewers", "message": "Too many viewers right now; retry soon."},
                              [("Retry-After", "30")])
        self.close_connection = True
        # A small kernel send buffer keeps a stalled viewer's backlog in our bounded queue,
        # where it coalesces into one snapshot, instead of thousands of stale events in the kernel.
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SSE_SNDBUF)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            self._stream(viewer)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.timeout):
            pass  # the viewer went away (or stopped reading for `timeout` seconds)
        except OSError as e:
            log.info("sse client dropped: %s", e)
        finally:
            self.app.remove_viewer(viewer)

    def _stream(self, viewer):
        snap = self.app.state()
        last = snap["move"]
        self._send_event("state", snap, prefix="retry: 3000\n")
        last_write = time.monotonic()
        while not self.app.closed.is_set():
            events, behind = viewer.take(timeout=1.0)
            wrote = False
            if behind:
                snap = self.app.state()
                last = snap["move"]
                self._send_event("state", snap)
                wrote = True
            for event, data in events:
                if event == "move":
                    if data["move"] <= last:
                        continue  # already covered by a snapshot this client has
                    last = data["move"]
                self._send_event(event, data)
                wrote = True
            if wrote:
                last_write = time.monotonic()
            elif self._peer_closed():
                return
            elif time.monotonic() - last_write >= HEARTBEAT_SECONDS:
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                last_write = time.monotonic()

    def _send_event(self, event, data, prefix=""):
        self.wfile.write(f"{prefix}event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode())
        self.wfile.flush()

    def _peer_closed(self):
        """An EventSource never sends after its request: readable with no data means it hung up."""
        readable, _, _ = select.select([self.connection], [], [], 0)
        if not readable:
            return False
        try:
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    # -- MCP

    def _mcp(self):
        origin = self.headers.get("Origin")
        if origin is not None and not origin_allowed(origin):
            return self._json(403, {"error": "forbidden_origin", "message": "Origin not allowed."})
        self.app.presence.seen("mcp", self.client_address_for_presence())
        version = self.headers.get("MCP-Protocol-Version")
        if version is not None and version not in MCP_VERSIONS:
            return self._rpc_error(400, None, -32600, f"Unsupported MCP-Protocol-Version: {version}")
        try:
            body = self._read_body()
        except BadRequest as e:
            return self._rpc_error(400, None, -32600, str(e))
        try:
            msg = json.loads(body)
        except ValueError:
            return self._rpc_error(400, None, -32700, "Parse error: body is not JSON.")
        if isinstance(msg, list):
            return self._rpc_error(400, None, -32600, "Batches are not supported.")
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return self._rpc_error(400, None, -32600, "Not a JSON-RPC 2.0 message.")
        if "method" not in msg:
            if "result" in msg or "error" in msg:
                return self._empty(202)  # a response to us; we never ask, so just acknowledge
            return self._rpc_error(400, None, -32600, "Missing method.")
        method, params = msg["method"], msg.get("params") or {}
        if not isinstance(method, str) or not isinstance(params, dict):
            return self._rpc_error(400, msg.get("id"), -32600, "Invalid method or params.")
        if "id" not in msg:
            return self._empty(202)  # notification (e.g. notifications/initialized)
        msg_id = msg["id"]
        if isinstance(msg_id, bool) or not isinstance(msg_id, (str, int)):
            return self._rpc_error(400, None, -32600, "id must be a string or an integer.")
        kind, value = mcp_dispatch(self.app, method, params)
        if kind == "error":
            return self._rpc_error(200, msg_id, *value)
        self._json(200, {"jsonrpc": "2.0", "id": msg_id, "result": value})

    def _rpc_error(self, status, msg_id, code, message):
        self._json(status, {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}})


KNOWN_PATHS = {"/api/state": "GET, HEAD", "/api/events": "GET", "/api": "GET, HEAD",
               "/healthz": "GET, HEAD", "/api/move": "POST", "/mcp": "POST"}

STATIC_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
                ".ico": "image/x-icon", ".json": "application/json", ".txt": "text/plain; charset=utf-8",
                ".webmanifest": "application/manifest+json", ".woff2": "font/woff2"}

API_DESCRIPTION = {
    "name": "The Tower",
    "about": "One shared Tower of Hanoi, 64 disks, 2^64-1 moves. Only the legend's next move is accepted.",
    "endpoints": {
        "GET /api/state": "The state object.",
        "POST /api/move": "Body optional: {\"from\":\"A\",\"to\":\"C\",\"expect\":12346}. Empty body makes the next move.",
        "GET /api/events": "Server-Sent Events: state, move, viewers; ': ping' every 15 s.",
        "GET /healthz": "{\"ok\":true,\"move\":n} after a real database read.",
    },
    "errors": {"bad_request": 400, "illegal": 422, "not_next": 409, "stale": 409, "finished": 409},
    "mcp": {"url": PUBLIC_ORIGIN + "/mcp", "transport": "streamable-http",
            "add": f"claude mcp add --transport http hanoi {PUBLIC_ORIGIN}/mcp",
            "tools": [t["name"] for t in TOOLS]},
}


class TowerServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, address, app, public_dir):
        self.app = app
        self.public_dir = Path(public_dir)
        super().__init__(address, Handler)

    def server_close(self):
        self.app.closed.set()
        super().server_close()


def make_server(host, port, db_path, max_viewers=1000, public_dir=None,
                online_window=300.0, online_tick=10.0, clock=time.monotonic):
    app = Tower(Store(db_path), max_viewers, online_window, clock)
    httpd = TowerServer((host, port), app, public_dir or Path(__file__).resolve().parent / "public")
    threading.Thread(target=app.run_online_ticker, args=(online_tick,), daemon=True, name="online").start()
    return httpd


def _env_int(name, default):
    raw = os.environ.get(name, str(default))
    try:
        return int(raw)
    except ValueError:
        sys.exit(f"{name} must be an integer, got {raw!r}")


def _stop(signum, frame):
    raise KeyboardInterrupt  # unwinds serve_forever in the main thread; every move is already committed


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    host = os.environ.get("BIND", "127.0.0.1")
    port = _env_int("PORT", 3004)
    db = os.environ.get("HANOI_DB", "./hanoi.db")
    server = make_server(host, port, db, _env_int("HANOI_MAX_VIEWERS", 1000),
                         online_window=_env_int("HANOI_ONLINE_WINDOW", 300))
    signal.signal(signal.SIGTERM, _stop)
    log.info("The Tower on http://%s:%d (db %s, move %d)", host, server.server_address[1], db,
             server.app.state()["move"])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.app.store.close()


if __name__ == "__main__":
    main()
