"""Specification of behaviour under load, hostile input and shutdown.

Run: python3 -m unittest test_robustness. Each test names the failure it prevents; the
numbers in the throughput test are scaled down to keep the suite fast.
"""

import errno
import http.client
import json
import os
import resource
import signal
import socket
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import live
import movelog
import server
from test_server import SSE, ServerProcess, ServerTest, free_port, wait_for


def raise_fd_limit(wanted):
    """Lift the soft descriptor limit as far as the hard limit allows; return the new soft limit."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = wanted if hard == resource.RLIM_INFINITY else min(wanted, hard)
    if soft < target:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    return resource.getrlimit(resource.RLIMIT_NOFILE)[0]


def raw_request(port, data, timeout=5):
    """Send raw bytes; return everything the server sends until it closes (or timeout)."""
    with socket.create_connection(("127.0.0.1", port)) as sock:
        sock.sendall(data)
        sock.settimeout(timeout)
        out = b""
        try:
            while chunk := sock.recv(65536):
                out += chunk
        except socket.timeout:
            out += b"<still open>"
        return out


# ---------------------------------------------------------------- B1: viewers do not slow movers

class ManyViewersDoNotSlowMovers(ServerProcess, unittest.TestCase):
    """Prevents: per-viewer work on the mover's path (it cut moves/s 40x at 300 viewers)."""

    VIEWERS = 200
    MOVERS = 4
    SECONDS = 1.5

    def moves_per_second(self, port):
        count, lock = [0], threading.Lock()
        end = time.monotonic() + self.SECONDS

        def mover():
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            while time.monotonic() < end:
                conn.request("POST", "/api/move", body=b"")
                response = conn.getresponse()
                response.read()
                if response.status == 200:
                    with lock:
                        count[0] += 1
            conn.close()
        threads = [threading.Thread(target=mover) for _ in range(self.MOVERS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return count[0] / self.SECONDS

    def test_throughput_with_200_viewers_stays_above_half_of_none(self):
        if raise_fd_limit(4096) < 2 * self.VIEWERS + 200:
            self.skipTest("descriptor limit too low for this many viewers")
        with tempfile.TemporaryDirectory() as tmp:
            port = free_port()
            self.start(os.path.join(tmp, "hanoi.db"), port, HANOI_MAX_VIEWERS="5000")
            alone = self.moves_per_second(port)
            viewers = [socket.create_connection(("127.0.0.1", port)) for _ in range(self.VIEWERS)]
            received = [0]
            stop = threading.Event()

            def drain():
                import selectors
                sel = selectors.DefaultSelector()
                for v in viewers:
                    v.sendall(b"GET /api/events HTTP/1.1\r\nHost: x\r\n\r\n")
                    v.setblocking(False)
                    sel.register(v, selectors.EVENT_READ)
                while not stop.is_set():
                    for key, _ in sel.select(0.2):
                        try:
                            received[0] += len(key.fileobj.recv(65536))
                        except BlockingIOError:
                            pass
            reader = threading.Thread(target=drain)
            reader.start()
            try:
                self.assertTrue(wait_for(lambda: self.call(port, "GET", "/api/state", {"X-Door": "web"})["viewers"]
                                         == self.VIEWERS, 20), "viewers did not all connect")
                before = received[0]
                watched = self.moves_per_second(port)
                self.assertGreater(received[0] - before, self.VIEWERS * 100, "control: viewers were fed")
            finally:
                stop.set()
                reader.join()
                for v in viewers:
                    v.close()
        self.assertGreaterEqual(watched, alone * 0.5,
                                f"{alone:.0f} moves/s alone, {watched:.0f} with {self.VIEWERS} viewers")


# ---------------------------------------------------------------- B2, S1: descriptors and slots

class HighDescriptorNumbers(ServerTest):
    """Prevents: select() raising on fds >= 1024, which killed every stream past ~1000 open files."""

    def setUp(self):
        if raise_fd_limit(4096) < 1400:
            self.skipTest("descriptor limit too low to push fds past 1024")
        self.junk = [os.open(os.devnull, os.O_RDONLY) for _ in range(1100)]
        self.addCleanup(lambda: [os.close(fd) for fd in self.junk])
        super().setUp()

    def test_a_viewer_on_a_descriptor_above_1024_streams_and_hangs_up_cleanly(self):
        sse = SSE(self.srv.port)
        try:
            sse.read_headers()
            self.assertEqual(sse.next_event()[0], "state")
            self.srv.move()
            self.assertEqual(sse.next_move()[1]["move"], 1)
            self.assertGreater(max(self.junk), 1024)
        finally:
            sse.close()
        self.assertTrue(wait_for(lambda: len(self.srv.app.viewers) == 0), "viewer slot leaked")


class ResetViewersFreeTheirSlot(ServerTest):

    def test_100_viewers_that_reset_right_after_the_request_leave_no_slot_behind(self):
        """Prevents: a slot leak (233 of 300 on macOS) when setsockopt failed before the try."""
        for _ in range(100):
            sock = socket.create_connection(("127.0.0.1", self.srv.port))
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            sock.sendall(b"GET /api/events HTTP/1.1\r\nHost: x\r\n\r\n")
            sock.close()
        self.assertTrue(wait_for(lambda: len(self.srv.app.viewers) == 0, 10),
                        f"{len(self.srv.app.viewers)} viewer slots leaked")


class AcceptFailures(unittest.TestCase):

    def test_running_out_of_descriptors_on_accept_is_logged_loudly(self):
        """Prevents: socketserver swallowing EMFILE, so a full server refused everyone silently."""
        def accept():
            raise OSError(errno.EMFILE, "Too many open files")
        fake = SimpleNamespace(socket=SimpleNamespace(accept=accept), _last_accept_error=0.0)
        with self.assertLogs("hanoi", level="ERROR") as logs, self.assertRaises(OSError):
            server.TowerServer.get_request(fake)
        self.assertIn("raise LimitNOFILE", logs.output[0])


# ---------------------------------------------------------------- hostile and broken requests

class BrokenRequests(ServerTest):

    def test_deeply_nested_json_is_400_and_parse_error_not_500(self):
        nested = "[" * 4000
        status, data = self.srv.move(nested)
        self.assertEqual((status, data), (400, {"error": "bad_request", "message": "Body is not valid JSON."}))
        status, data, _ = self.srv.request("POST", "/mcp", nested, {"Content-Type": "application/json"})
        self.assertEqual((status, data["error"]["code"]), (400, -32700))

    def test_a_body_shorter_than_its_content_length_is_400(self):
        with socket.create_connection(("127.0.0.1", self.srv.port)) as sock:
            sock.sendall(b"POST /api/move HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\n{}")
            sock.shutdown(socket.SHUT_WR)
            sock.settimeout(5)
            response = b""
            while chunk := sock.recv(65536):
                response += chunk
        self.assertTrue(response.startswith(b"HTTP/1.1 400"), response[:60])
        self.assertIn(b"Body shorter than its Content-Length.", response)
        self.assertEqual(self.srv.state()["move"], 0)

    def test_a_body_that_never_arrives_is_408_without_a_traceback(self):
        with mock.patch.object(server, "BODY_TIMEOUT", 0.3):
            with self.assertNoLogs("hanoi", level="ERROR"):
                response = raw_request(self.srv.port,
                                       b"POST /api/move HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\n{",
                                       timeout=5)
        self.assertTrue(response.startswith(b"HTTP/1.1 408"), response[:60])
        self.assertNotIn(b"Traceback", response)

    def test_an_early_refusal_closes_a_connection_whose_body_was_not_read(self):
        """Prevents: the unread body being parsed as the next request on a keep-alive connection."""
        body = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
        request = (b"POST /mcp HTTP/1.1\r\nHost: x\r\nOrigin: https://evil.example\r\n"
                   b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
        response = raw_request(self.srv.port, request, timeout=3)
        self.assertTrue(response.startswith(b"HTTP/1.1 403"), response[:60])
        self.assertNotIn(b"<still open>", response)

    def test_params_that_are_not_an_object_are_invalid_params(self):
        status, data, _ = self.srv.request("POST", "/mcp", json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": []}), {"Content-Type": "application/json"})
        self.assertEqual((status, data["error"]), (200, {"code": -32602, "message": "Invalid params: expected an object."}))

    def test_control_characters_in_the_request_line_are_escaped_in_the_log(self):
        with self.assertLogs("hanoi", level="INFO") as logs:
            raw_request(self.srv.port, b"GET /\x1b[31mred HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        line = next(o for o in logs.output if "red" in o)
        self.assertNotIn("\x1b", line)
        self.assertIn("\\x1b[31mred", line)

    def test_a_failure_after_the_stream_started_is_logged_not_written_into_it(self):
        def broken(*args):
            raise RuntimeError("fan-out exploded")
        self.srv.app.fanout.attach = broken
        with self.assertLogs("hanoi", level="ERROR"):
            response = raw_request(self.srv.port, b"GET /api/events HTTP/1.1\r\nHost: x\r\n\r\n", timeout=3)
        self.assertIn(b"event: state", response)
        self.assertNotIn(b'"error":"internal"', response)


# ---------------------------------------------------------------- presence and stats

class PresenceLimits(unittest.TestCase):

    def test_ipv6_clients_are_counted_per_64(self):
        presence = live.Presence(300)
        presence.seen("api", "2a00:1450:4001:81c::1")
        presence.seen("api", "2a00:1450:4001:81c:ffff::2")
        presence.seen("api", "2a00:1450:4001:81d::1")
        self.assertEqual(presence.counts()["api"], 2)

    def test_the_count_saturates_at_the_cap_instead_of_growing_memory(self):
        presence = live.Presence(300)
        presence.MAX_CLIENTS = 3
        for i in range(10):
            presence.seen("api", f"81.2.69.{i}")
        self.assertEqual(presence.counts()["api"], 3)
        with self.assertLogs("hanoi", level="WARNING"):
            presence.prune()

    def test_counting_does_not_prune_only_the_prune_does(self):
        now = [1000.0]
        presence = live.Presence(300, clock=lambda: now[0])
        presence.seen("mcp", "81.2.69.1")
        now[0] += 301
        self.assertEqual(presence.counts()["mcp"], 1)
        presence.prune()
        self.assertEqual(presence.counts()["mcp"], 0)


class StatsSingleFlight(ServerTest):

    def test_concurrent_cache_misses_run_one_scan(self):
        """Prevents: N simultaneous /api/stats misses each scanning the whole log."""
        calls = []
        original = movelog.stats

        def slow_stats(conn):
            calls.append(1)
            time.sleep(0.2)
            return original(conn)
        with mock.patch.object(movelog, "stats", slow_stats):
            threads = [threading.Thread(target=self.srv.app.stats) for _ in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(len(calls), 1)


# ---------------------------------------------------------------- N7: shutdown

class GracefulShutdown(ServerProcess, unittest.TestCase):

    def test_sigterm_under_load_loses_no_acknowledged_move_and_acknowledges_every_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "hanoi.db")
            port = free_port()
            proc = self.start(db, port)
            acknowledged, lock, stop = [], threading.Lock(), threading.Event()

            def mover():
                while not stop.is_set():
                    try:
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                        conn.request("POST", "/api/move", body=b"")
                        resp = conn.getresponse()
                        data = json.loads(resp.read())
                        conn.close()
                    except (OSError, http.client.HTTPException, ValueError):
                        continue
                    if resp.status == 200:
                        with lock:
                            acknowledged.append(data["moved"]["move"])
            threads = [threading.Thread(target=mover) for _ in range(8)]
            for t in threads:
                t.start()
            time.sleep(0.7)
            proc.send_signal(signal.SIGTERM)
            exit_code = proc.wait(15)
            stop.set()
            for t in threads:
                t.join()
            conn = sqlite3.connect(db)
            committed = int(conn.execute("SELECT move FROM tower").fetchone()[0])
            logged = conn.execute("SELECT COUNT(*) FROM moves").fetchone()[0]
            conn.close()
        self.assertEqual(exit_code, 0)
        self.assertGreater(len(acknowledged), 0, "control: moves were made before the signal")
        self.assertEqual(sorted(acknowledged), list(range(1, committed + 1)),
                         "every committed move must have been acknowledged, and only those")
        self.assertEqual(logged, committed)


if __name__ == "__main__":
    unittest.main()


class FanoutReleasesViewersItCannotAdopt(unittest.TestCase):

    def test_a_socket_dead_before_adoption_frees_its_thread_and_slot(self):
        # Prevents: a viewer thread waiting forever, holding a slot, when register() fails.
        fanout = live.Fanout(broadcaster=None)
        alive_a, alive_b = socket.socketpair()
        dead_a, dead_b = socket.socketpair()
        dead_done = fanout.attach(dead_a, 0, 0)
        alive_done = fanout.attach(alive_a, 0, 0)
        dead_a.close()  # fileno() is now -1: register() raises
        fanout._adopt()
        self.assertTrue(dead_done.is_set(), "the dead viewer's thread is released")
        self.assertFalse(alive_done.is_set(), "the live viewer is still adopted")
        self.assertEqual(list(fanout.conns.values())[0].sock, alive_a)
        self.assertEqual(len(fanout.conns), 1)
        for s in (alive_a, alive_b, dead_b):
            s.close()
