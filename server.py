"""The Tower: one shared 64-disk Tower of Hanoi over HTTP, SSE and MCP.

Python 3 standard library only. One process, one lock around read-check-write,
SQLite commit before any broadcast or response. See SPEC.md for the contract.
"""

import contextlib
import datetime
import errno
import json
import logging
import os
import signal
import socket
import sqlite3
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import geoip
import live
import movelog
import tower

log = logging.getLogger("hanoi")

PUBLIC_ORIGIN = "https://hanoi.keepanchored.com"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
MAX_BODY = 4096
HEARTBEAT_SECONDS = 15.0
SSE_SNDBUF = 8192
BODY_TIMEOUT = 10.0  # seconds to receive a request body once its headers are in
MCP_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DOORS = ("web", "api", "mcp")
ERROR_STATUS = {"finished": 409, "stale": 409, "not_next": 409, "illegal": 422}


class BadRequest(Exception):
    pass


class RequestTimeout(Exception):
    pass


def _printable(text):
    """Control characters in a client-supplied request line must not reach the log raw."""
    return "".join(ch if " " <= ch <= "~" else f"\\x{ord(ch):02x}" for ch in text)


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
    """The counter row (decimal TEXT: n and the counters can pass 2^63) and the move log."""

    def __init__(self, path):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS tower (id INTEGER PRIMARY KEY CHECK (id = 1),"
            " move TEXT NOT NULL, by_web TEXT NOT NULL, by_api TEXT NOT NULL, by_mcp TEXT NOT NULL)")
        self.conn.execute("INSERT OR IGNORE INTO tower VALUES (1, '0', '0', '0', '0')")
        for statement in movelog.SCHEMA:
            self.conn.execute(statement)
        if movelog.backfill_counts(self.conn):
            log.info("move log: country and client totals backfilled from the existing log")
        self.conn.commit()

    def load(self):
        row = self.conn.execute("SELECT move, by_web, by_api, by_mcp FROM tower WHERE id = 1").fetchone()
        return int(row[0]), dict(zip(DOORS, (int(v) for v in row[1:])))

    def save(self, n, by_door, log_entry=None):
        """Counter update and move-log row in one transaction: both land or neither does."""
        try:
            self.conn.execute("UPDATE tower SET move = ?, by_web = ?, by_api = ?, by_mcp = ? WHERE id = 1",
                              (str(n), *(str(by_door[d]) for d in DOORS)))
            if log_entry is not None:
                movelog.insert(self.conn, n, *log_entry)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    @contextlib.contextmanager
    def reader(self):
        """A fresh read-only connection: WAL readers never wait for, or see half of, a move."""
        uri = "file:" + urllib.parse.quote(os.path.abspath(self.path)) + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            yield conn
        finally:
            conn.close()

    def read_move_fresh(self):
        """A real read through a new read-only connection, for /healthz."""
        with self.reader() as conn:
            return int(conn.execute("SELECT move FROM tower WHERE id = 1").fetchone()[0])

    def close(self):
        self.conn.close()


# ---------------------------------------------------------------- the tower

class Tower:
    def __init__(self, store, max_viewers=1000, online_window=300.0, clock=time.monotonic,
                 geo=None, stats_ttl=5.0, poll_seconds=4):
        self.store = store
        self.geo = geo or geoip.GeoIP()
        self.stats_ttl = stats_ttl
        self._stats_cache = (float("-inf"), None)
        self._stats_lock = threading.Lock()   # single flight: concurrent misses wait for one scan
        self.max_viewers = max_viewers
        self.poll_seconds = poll_seconds      # how often a page without a live slot should poll
        self.lock = threading.Lock()          # serialises every move
        self.viewers_lock = threading.Lock()
        self.viewers = set()
        self.presence = live.Presence(online_window, clock)
        self.closed = threading.Event()
        self.closing = False                  # set on shutdown: moves are refused from then on
        self._inflight = 0                    # POST requests between arrival and response
        self._inflight_cond = threading.Condition()
        n, by_door = store.load()
        self._snap = (n, by_door)              # replaced, never mutated: lock-free consistent reads
        # Wall-clock facts every viewer shares (pace, "last move ago"): from the log, not a tab.
        self._first_at, self._last_at = movelog.first_and_last_at(store.conn)
        self.live = live.Broadcaster(self._snap, self.state, self.online)
        self.fanout = live.Fanout(self.live, HEARTBEAT_SECONDS, stall_timeout=Handler.timeout)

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
            "first_move_at": self._first_at,
            "last_move_at": self._last_at,
            "online": self.online(),
            # Same for every requester (the response is cached for web pages): the page opens
            # a stream while used < cap, otherwise it polls /api/state every poll_seconds.
            "live": {"used": len(self.viewers), "cap": self.max_viewers, "poll_seconds": self.poll_seconds},
        }

    def who(self, address, client):
        """Country and client for one request. The address goes no further."""
        return {"country": self.geo.country(address), "client": client}

    def move(self, src, dst, expect, door, who):
        """Returns (http_status, payload)."""
        with self.lock:
            if self.closing:
                return 503, {"error": "unavailable", "message": "The server is restarting; try again in a moment."}
            n, by_door = self._snap
            result = tower.decide(n, src, dst, expect)
            if isinstance(result, tower.Refusal):
                return ERROR_STATUS[result.code], {
                    "error": result.code, "message": result.message, "state": self.state()}
            new_by_door = dict(by_door, **{door: by_door[door] + 1})
            at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")
            at = at.replace("+00:00", "Z")
            self.store.save(result.move, new_by_door, (at, door, who))  # commit first ...
            self._first_at = self._first_at or at
            self._last_at = at
            snap = self._snap = (result.move, new_by_door)
            moved = result.as_dict()
            self.live.publish_move(snap, dict(moved, door=door, at=at, **who))  # ... then hand to the broadcaster
        return 200, {"moved": moved, "state": self.state(snap)}

    def moved_by(self, n):
        """The log entry of move n. Returns (http_status, payload)."""
        current = self._snap[0]
        with self.store.reader() as conn:
            entry = movelog.get(conn, n) if 1 <= n <= tower.total_moves() else None
        if entry:
            return 200, entry
        if not 1 <= n <= tower.total_moves():
            message = f"There is no move {n:,}: moves are numbered 1 to {tower.total_moves():,}."
        elif n > current:
            message = f"Move {n:,} has not been made yet: the tower is at move {current:,}."
        else:
            message = f"Move {n:,} was made before the move log existed, so nobody knows who made it."
        return 404, {"error": "not_found", "message": message}

    def recent(self, before, limit):
        with self.store.reader() as conn:
            return movelog.page(conn, before, limit)

    def stats(self):
        """SQL aggregates, cached for `stats_ttl` s so a busy page cannot turn them into a scan loop."""
        def fresh_cache():
            computed_at, cached = self._stats_cache
            return cached if cached is not None and time.monotonic() - computed_at < self.stats_ttl else None
        cached = fresh_cache()
        if cached is not None:
            return cached
        with self._stats_lock:
            cached = fresh_cache()  # someone else may have scanned while we waited
            if cached is not None:
                return cached
            with self.store.reader() as conn:
                fresh = movelog.stats(conn)
            self._stats_cache = (time.monotonic(), fresh)
            return fresh

    def add_viewer(self, viewer):
        """Register a viewer; False when the cap is reached. The broadcaster announces the count."""
        with self.viewers_lock:
            if len(self.viewers) >= self.max_viewers:
                return False
            self.viewers.add(viewer)
            return True

    def remove_viewer(self, viewer):
        with self.viewers_lock:
            self.viewers.discard(viewer)

    def run_broadcaster(self, tick, online_tick):
        """~5 Hz frames for viewers; presence expiry every `online_tick` s rides the same thread."""
        last_prune = [time.monotonic()]

        def prune_when_due():
            if time.monotonic() - last_prune[0] >= online_tick:
                last_prune[0] = time.monotonic()
                self.presence.prune()
        self.live.run(self.closed, tick, prune_when_due)

    # -- graceful shutdown

    @contextlib.contextmanager
    def inflight(self):
        with self._inflight_cond:
            self._inflight += 1
        try:
            yield
        finally:
            with self._inflight_cond:
                self._inflight -= 1
                self._inflight_cond.notify_all()

    def shutdown(self, grace=5.0):
        """Refuse new moves, let in-flight responses go out, then close the store under the lock."""
        with self.lock:
            self.closing = True
        started = time.monotonic()
        with self._inflight_cond:
            drained = self._inflight_cond.wait_for(lambda: self._inflight == 0, grace)
            left = self._inflight
        log.info("shutdown: in-flight requests %s after %.2f s (%d left)",
                 "drained" if drained else "NOT drained", time.monotonic() - started, left)
        with self.lock:
            self.store.close()
        self.closed.set()
        self.live.wake_all()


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
    {
        "name": "who_moved",
        "description": (
            "Who made move number `move` of the shared tower: when, through which door (web, api, mcp), "
            "from which country and with which client. IP addresses are never stored. Moves made "
            "before the log existed have no entry. Client names are self-declared by whoever moved and may be inaccurate; they come from a fixed list of known products, anything else is \"other\"."),
        "inputSchema": {"type": "object", "properties": {"move": {"type": "integer", "minimum": 1, "description": "Move number to look up, 1 to the current move."}},
                        "required": ["move"], "additionalProperties": False},
        "annotations": {"title": "Who made a move", "readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "recent_moves",
        "description": (
            "The move log, newest first: up to `limit` (1-200, default 50) moves before move `before`. "
            "Page with next_before. Client names are self-declared by whoever moved and may be inaccurate; they come from a fixed list of known products, anything else is \"other\"."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "before": {"type": "integer", "minimum": 1, "description": "Return moves numbered below this one; omit for the newest. Use next_before to page."},
                "limit": {"type": "integer", "minimum": 1, "maximum": movelog.MAX_LIMIT, "description": "How many moves to return, default 50."},
            },
            "additionalProperties": False,
        },
        "annotations": {"title": "Recent moves", "readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "move_stats",
        "description": "Who moves the tower: top countries, top clients, logged moves. Client names are self-declared by whoever moved and may be inaccurate; they come from a fixed list of known products, anything else is \"other\".",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"title": "Move statistics", "readOnlyHint": True, "openWorldHint": False},
    },
]

MCP_INSTRUCTIONS = (
    "One shared Tower of Hanoi with 64 disks; everyone moves the same tower. Use get_tower to look, "
    "make_move with no arguments to make the legend's next move.")


def _tool_result(obj, is_error=False):
    return {"content": [{"type": "text", "text": json.dumps(obj)}], "structuredContent": obj, "isError": is_error}


def _log_tool(app, name, args):
    if name == "move_stats":
        return _tool_result(app.stats())
    try:
        if name == "who_moved":
            n = args.get("move")
            if isinstance(n, bool) or not isinstance(n, int) or n < 1:
                raise ValueError("\"move\" must be a positive integer.")
            status, payload = app.moved_by(n)
            return _tool_result(payload, status != 200)
        before, limit = movelog.parse_page_args(args.get("before"), args.get("limit"))
    except ValueError as e:
        return _tool_result({"error": "bad_request", "message": str(e)}, True)
    return _tool_result(app.recent(before, limit))


def mcp_dispatch(app, method, params, who):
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
            status, payload = app.move(src, dst, expect, "mcp", who)
            return "result", _tool_result(payload, status != 200)
        if name in ("who_moved", "recent_moves", "move_stats"):
            return "result", _log_tool(app, name, args if isinstance(args, dict) else {})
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
        log.info("%s", _printable(fmt % args))  # never the client address: see SPEC "Move log"

    def send_response(self, code, message=None):
        self._response_started = True  # from here on, an error must not write a second response
        super().send_response(code, message)

    def send_error(self, code, message=None, explain=None):
        """JSON instead of the stdlib HTML error page (malformed requests, etc.)."""
        self.close_connection = True
        try:
            self._json(code, {"error": "http_error", "message": message or "Request refused."})
        except OSError:
            pass

    def _json(self, status, obj, headers=(), cache_control="no-store"):
        body = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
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
            raise BadRequest(f"Body larger than {MAX_BODY} bytes.")
        self._body_consumed = True
        self.connection.settimeout(BODY_TIMEOUT)
        try:
            body = self.rfile.read(length)
        except socket.timeout:
            self.close_connection = True
            raise RequestTimeout() from None
        finally:
            self.connection.settimeout(self.timeout)
        if len(body) < length:
            self.close_connection = True
            raise BadRequest("Body shorter than its Content-Length.")
        return body

    def _route(self, routes):
        path = urllib.parse.urlsplit(self.path).path
        self._response_started = False
        self._body_consumed = False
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
        except RequestTimeout:
            self._json(408, {"error": "timeout", "message": f"The body did not arrive within {BODY_TIMEOUT:g} s."})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.timeout):
            self.close_connection = True
        except Exception:
            log.exception("unhandled error on %s %s", self.command, _printable(self.path))
            self.close_connection = True
            if not self._response_started:  # never append a JSON 500 to a response already under way
                try:
                    self._json(500, {"error": "internal", "message": "Something broke on our side; it is logged."})
                except Exception:
                    pass
        finally:
            if not self._body_consumed and self._may_have_body():
                self.close_connection = True  # an unread body would be parsed as the next request

    def _may_have_body(self):
        return (self.headers.get("Content-Length", "").strip() not in ("", "0")
                or "Transfer-Encoding" in self.headers)

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/api/moves/"):
            return self._route({path: lambda: self._get_moved_by(path[len("/api/moves/"):])})
        self._route({"/api/state": self._get_state, "/api/events": self._events, "/api": self._describe,
                     "/healthz": self._healthz, "/api/moves": self._get_moves, "/api/stats": self._get_stats})

    def do_HEAD(self):
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/api/moves/"):
            return self._route({path: lambda: self._get_moved_by(path[len("/api/moves/"):])})
        self._route({"/api/state": self._get_state, "/api": self._describe, "/healthz": self._healthz,
                     "/api/moves": self._get_moves, "/api/stats": self._get_stats})

    def do_POST(self):
        with self.app.inflight():  # shutdown waits for these responses before closing the store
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

    def _who(self, client=None):
        return self.app.who(self.client_address_for_presence(),
                            client or movelog.client_from_user_agent(self.headers.get("User-Agent")))

    def _is_web(self):
        return self.headers.get("X-Door", "").strip().lower() == "web"

    def _note_api_client(self):
        if not self._is_web():
            self.app.presence.seen("api", self.client_address_for_presence())

    def _get_state(self):
        self._note_api_client()
        # Pages share one answer per second through nginx's cache; machines always get a fresh one.
        cache = "public, max-age=1" if self._is_web() else "no-store"
        self._json(200, self.app.state(), [("Vary", "X-Door")], cache_control=cache)

    def _describe(self):
        self._json(200, API_DESCRIPTION)

    def _healthz(self):
        try:
            n = self.app.store.read_move_fresh()
        except Exception as e:
            log.error("healthz: database unreadable: %s", e)
            return self._json(503, {"ok": False, "message": "Database unreadable."})
        self._json(200, {"ok": True, "move": n, "geoip": self.app.geo.loaded})

    def _post_move(self):
        self._note_api_client()
        try:
            body = self._read_body()
            try:
                obj = json.loads(body) if body.strip() else None
            except (ValueError, RecursionError):
                raise BadRequest("Body is not valid JSON.") from None
            src, dst, expect = parse_move_args(obj)
        except BadRequest as e:
            return self._json(400, {"error": "bad_request", "message": str(e)})
        door = "web" if self._is_web() else "api"
        status, payload = self.app.move(src, dst, expect, door, self._who())
        self._json(status, payload)

    def _get_moved_by(self, raw):
        if not (raw.isascii() and raw.isdigit()) or len(raw) > 25:
            return self._not_found()
        status, payload = self.app.moved_by(int(raw))
        self._json(status, payload)

    def _get_moves(self):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=True)
        first = {k: v[0] for k, v in query.items()}
        try:
            before, limit = movelog.parse_page_args(first.get("before"), first.get("limit"))
        except ValueError as e:
            return self._json(400, {"error": "bad_request", "message": str(e)})
        self._json(200, self.app.recent(before, limit))

    def _get_stats(self):
        self._json(200, self.app.stats())

    # -- SSE

    def _events(self):
        viewer = object()
        registered = False
        try:
            registered = self.app.add_viewer(viewer)
            if not registered:
                return self._json(503, {"error": "too_many_viewers",
                                        "message": "All live slots are taken; poll /api/state instead."},
                                  [("Retry-After", "60")])
            self.close_connection = True
            # A small kernel send buffer keeps a stalled viewer from buffering thousands of stale
            # events in the kernel: it blocks instead, falls behind, and catches up by snapshot.
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SSE_SNDBUF)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            self._stream()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.timeout):
            self.close_connection = True  # the viewer went away (or stopped reading for `timeout` s)
        except OSError as e:
            self.close_connection = True
            log.info("sse client dropped: %s", e)
        finally:
            if registered:
                self.app.remove_viewer(viewer)

    def _stream(self):
        """Send the current committed state, then hand the socket to the fan-out thread."""
        gen, snap = self.app.live.opening()
        self._write(b"retry: 3000\n" + live.sse("state", self.app.state(snap)))
        done = self.app.fanout.attach(self.connection, gen, snap[0])
        # The fan-out thread sets `done` when the viewer leaves and for every viewer at shutdown.
        # The timeout is only a backstop: a 1 s wake-up in each of 3,000 parked threads cost
        # 115% of a core with nothing happening (0.9% at 60 s).
        while not done.wait(60.0) and not self.app.closed.is_set():
            pass

    def _write(self, data):
        self.wfile.write(data)
        self.wfile.flush()

    # -- MCP

    def _mcp(self):
        origin = self.headers.get("Origin")
        if origin is not None and not origin_allowed(origin):
            return self._json(403, {"error": "forbidden_origin", "message": "Origin not allowed."})
        self.app.presence.seen("mcp", self.client_address_for_presence())
        who = self._who(movelog.client_from_session_id(self.headers.get("Mcp-Session-Id")))
        version = self.headers.get("MCP-Protocol-Version")
        if version is not None and version not in MCP_VERSIONS:
            return self._rpc_error(400, None, -32600, f"Unsupported MCP-Protocol-Version: {version}")
        try:
            body = self._read_body()
        except BadRequest as e:
            return self._rpc_error(400, None, -32600, str(e))
        try:
            msg = json.loads(body)
        except (ValueError, RecursionError):
            return self._rpc_error(400, None, -32700, "Parse error: body is not JSON.")
        if isinstance(msg, list):
            return self._rpc_error(400, None, -32600, "Batches are not supported.")
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return self._rpc_error(400, None, -32600, "Not a JSON-RPC 2.0 message.")
        if "method" not in msg:
            if "result" in msg or "error" in msg:
                return self._empty(202)  # a response to us; we never ask, so just acknowledge
            return self._rpc_error(400, None, -32600, "Missing method.")
        method, params = msg["method"], msg.get("params", {})
        if not isinstance(method, str):
            return self._rpc_error(400, msg.get("id"), -32600, "Invalid method.")
        if "id" not in msg:
            return self._empty(202)  # notification (e.g. notifications/initialized)
        msg_id = msg["id"]
        if isinstance(msg_id, bool) or not isinstance(msg_id, (str, int)):
            return self._rpc_error(400, None, -32600, "id must be a string or an integer.")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return self._rpc_error(200, msg_id, -32602, "Invalid params: expected an object.")
        kind, value = mcp_dispatch(self.app, method, params, who)
        if kind == "error":
            return self._rpc_error(200, msg_id, *value)
        headers = []
        if method == "initialize":
            client = movelog.client_from_client_info(params.get("clientInfo"))
            headers.append(("Mcp-Session-Id", movelog.new_session_id(client)))
        self._json(200, {"jsonrpc": "2.0", "id": msg_id, "result": value}, headers)

    def _rpc_error(self, status, msg_id, code, message):
        self._json(status, {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}})


KNOWN_PATHS = {"/api/state": "GET, HEAD", "/api/events": "GET", "/api": "GET, HEAD",
               "/api/moves": "GET, HEAD", "/api/stats": "GET, HEAD",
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
        "GET /healthz": "{\"ok\":true,\"move\":n,\"geoip\":bool} after a real database read.",
        "GET /api/moves/{n}": "Who made move n: at, door, country, client. No IP addresses are stored.",
        "GET /api/moves?before=n&limit=50": "The move log, newest first; page with next_before.",
        "GET /api/stats": "Top countries and clients, logged moves.",
    },
    "errors": {"bad_request": 400, "illegal": 422, "not_next": 409, "stale": 409, "finished": 409},
    "mcp": {"url": PUBLIC_ORIGIN + "/mcp", "transport": "streamable-http",
            "add": f"claude mcp add --transport http hanoi {PUBLIC_ORIGIN}/mcp",
            "tools": [t["name"] for t in TOOLS]},
}


class TowerServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 1024  # bursts of thousands of connects: kernel caps it at somaxconn
    _last_accept_error = 0.0

    def __init__(self, address, app, public_dir):
        self.app = app
        self.public_dir = Path(public_dir)
        super().__init__(address, Handler)

    def get_request(self):
        """socketserver drops accept() errors silently; out of descriptors must be loud."""
        try:
            return self.socket.accept()
        except OSError as e:
            if e.errno in (errno.EMFILE, errno.ENFILE):
                now = time.monotonic()
                if now - self._last_accept_error >= 10:
                    self._last_accept_error = now
                    log.error("accept() failed: %s. Viewers and requests are being refused; "
                              "raise LimitNOFILE (open SSE streams use one descriptor each).", e)
                time.sleep(0.05)  # the listener stays readable: do not spin on it
            raise

    def handle_error(self, request, client_address):
        """No tracebacks for clients that hung up; others logged once, without the address."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, socket.timeout)):
            return
        log.exception("unhandled error in a request thread")

    def server_close(self):
        """Stop accepting, then let the tower finish in-flight moves before the store closes."""
        super().server_close()
        self.app.shutdown()


def make_server(host, port, db_path, max_viewers=1000, public_dir=None,
                online_window=300.0, online_tick=10.0, clock=time.monotonic,
                geo=None, stats_ttl=5.0, live_tick=0.2, poll_seconds=4):
    app = Tower(Store(db_path), max_viewers, online_window, clock, geo, stats_ttl, poll_seconds)
    httpd = TowerServer((host, port), app, public_dir or Path(__file__).resolve().parent / "public")
    threading.Thread(target=app.run_broadcaster, args=(live_tick, online_tick), daemon=True,
                     name="broadcaster").start()
    threading.Thread(target=app.fanout.run, args=(app.closed,), daemon=True, name="fanout").start()
    return httpd


def _env_int(name, default):
    raw = os.environ.get(name, str(default))
    try:
        return int(raw)
    except ValueError:
        sys.exit(f"{name} must be an integer, got {raw!r}")


def _load_geoip(path):
    if not path:
        log.warning("HANOI_GEOIP_CSV is not set: every country will be null")
        return geoip.GeoIP()
    started = time.monotonic()
    try:
        geo = geoip.GeoIP.load(path)
    except Exception as e:  # any failure (zlib.error included) must not crash-loop the service
        log.error("GeoIP file unusable, every country will be null: %s: %s", type(e).__name__, e)
        return geoip.GeoIP()
    log.info("GeoIP: %d IPv4 + %d IPv6 ranges from %s in %.1f s (%d rows without a valid country skipped)",
             len(geo.v4), len(geo.v6), path, time.monotonic() - started, geo.skipped)
    return geo


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    host = os.environ.get("BIND", "127.0.0.1")
    port = _env_int("PORT", 3004)
    db = os.environ.get("HANOI_DB", "./hanoi.db")
    server = make_server(host, port, db, _env_int("HANOI_MAX_VIEWERS", 1000),
                         online_window=_env_int("HANOI_ONLINE_WINDOW", 300),
                         poll_seconds=_env_int("HANOI_POLL_SECONDS", 4),
                         geo=_load_geoip(os.environ.get("HANOI_GEOIP_CSV")))
    def stop(signum, frame):
        # Ask serve_forever to return at its next loop boundary, from another thread (shutdown()
        # blocks until it does). Raising in the main thread instead could interrupt accept()
        # mid-handoff, and socketserver would then half-close a socket a handler thread was
        # still using: the move committed, its response lost.
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("The Tower on http://%s:%d (db %s, move %d)", host, server.server_address[1], db,
             server.app.state()["move"])
    try:
        server.serve_forever()
    finally:
        server.server_close()
        log.info("stopped at move %d", server.app.state()["move"])


if __name__ == "__main__":
    main()
