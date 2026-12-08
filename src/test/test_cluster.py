#!/usr/bin/env python3
"""Controller table: register, submit, activate, delete, exit, and a lost worker."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "tools"))

from cluster import Cluster, Reject, post_json, serve  # noqa: E402


class Poster:
    def __init__(self):
        self.calls = []
        self.executable = {"/bin/probe": True}
        self.fail_start = False
        self.pid = 42
        self.kill_down = False

    def __call__(self, url, payload):
        self.calls.append((url, payload))
        if url.endswith("/executable"):
            return 200, {"ok": self.executable.get(payload["exec_path"], False)}
        if url.endswith("/start"):
            if self.fail_start:
                return 500, {"pid": 0}
            self.pid += 1
            return 200, {"pid": self.pid}
        if url.endswith("/kill"):
            if self.kill_down:
                return 0, {"error": "down"}
            return 200, {"ok": True}
        return 0, {"error": url}


def cluster():
    poster = Poster()
    return Cluster(ttl=3, poster=poster), poster


class TableTest(unittest.TestCase):
    def test_register_and_place(self):
        table, poster = cluster()
        table.register({"hostname": "alpha", "address": "http://127.0.0.1:9001", "cpus": [0, 2, 1]})
        table.register({"hostname": "beta", "address": "http://127.0.0.1:9002", "cpus": [3]})
        with self.assertRaises(Reject) as one:
            table.submit({"daemons": [{"exec_path": "/bin/probe", "hostname": "beta"}]})
        self.assertEqual(one.exception.status, 400)
        self.assertIn("one cpu", one.exception.error)
        with self.assertRaises(Reject) as missing:
            table.submit({"daemons": [{"exec_path": "/bin/probe", "hostname": "gamma"}]})
        self.assertEqual(missing.exception.status, 400)
        poster.executable["/bin/missing"] = False
        with self.assertRaises(Reject) as bad:
            table.submit({"daemons": [
                {"exec_path": "/bin/probe", "hostname": "alpha"},
                {"exec_path": "/bin/missing", "hostname": "alpha"},
            ]})
        self.assertEqual(bad.exception.status, 400)
        self.assertEqual(table.map()["daemons"], [])

        stored = table.submit({"daemons": [
            {"exec_path": "/bin/probe", "hostname": "alpha", "env": {"A": "b"}, "listen_port": 9},
        ]})
        self.assertEqual(stored["daemons"][0]["daemon_id"], "d1")
        self.assertEqual(stored["daemons"][0]["cpu"], 1)
        self.assertEqual(stored["daemons"][0]["state"], "pending")

        started = table.activate()
        row = started["daemons"][0]
        self.assertEqual(row["state"], "running")
        self.assertEqual(row["pid"], 43)
        start = [call for call in poster.calls if call[0].endswith("/start")][-1]
        self.assertEqual(start[1]["daemon_id"], "d1")
        self.assertEqual(start[1]["cpu"], 1)
        self.assertEqual(start[1]["env"], {"A": "b"})
        self.assertEqual(start[1]["listen_port"], 9)

        table.delete({"daemon_id": "d1"})
        self.assertEqual(table.map()["daemons"], [])
        self.assertTrue(poster.calls[-1][0].endswith("/kill"))

    def test_start_failure_stays_pending(self):
        table, poster = cluster()
        table.register({"hostname": "alpha", "address": "http://10.0.0.2:9", "cpus": [0, 1]})
        table.submit({"daemons": [{"exec_path": "/bin/probe", "hostname": "alpha", "cpu": 1}]})
        poster.fail_start = True
        row = table.activate()["daemons"][0]
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["error"], "start failed")

    def test_worker_lost_is_not_restarted(self):
        table, _poster = cluster()
        table.register({"hostname": "alpha", "address": "http://10.0.0.3:9", "cpus": [4, 5]}, now=10)
        table.submit({"daemons": [{"exec_path": "/bin/probe", "hostname": "alpha"}]}, now=10)
        table.activate(now=10)
        table.sweep(now=10 + 3)
        self.assertEqual(table.map(now=10 + 3)["daemons"][0]["state"], "running")
        table.sweep(now=10 + 3.1)
        lost = table.map(now=10 + 3.1)
        self.assertFalse(lost["hosts"][0]["connected"])
        self.assertEqual(lost["daemons"][0]["state"], "exited")
        self.assertEqual(lost["daemons"][0]["exit_code"], -1)
        self.assertEqual(lost["daemons"][0]["log"], "worker lost")
        table.register({"hostname": "alpha", "address": "http://10.0.0.3:9", "cpus": [4, 5]}, now=20)
        again = table.map(now=20)
        self.assertTrue(again["hosts"][0]["connected"])
        self.assertEqual(again["daemons"][0]["state"], "exited")
        table.exited({"daemon_id": "d1", "exit_code": 0, "log": "late"})
        self.assertEqual(table.map(now=20)["daemons"][0]["log"], "worker lost")

    def test_exit_report(self):
        table, _poster = cluster()
        table.register({"hostname": "alpha", "address": "http://10.0.0.4:9", "cpus": [0, 1]})
        table.submit({"daemons": [{"exec_path": "/bin/probe", "hostname": "alpha"}]})
        table.activate()
        table.exited({"daemon_id": "d1", "exit_code": 0, "log": "done"})
        row = table.map()["daemons"][0]
        self.assertEqual(row["state"], "exited")
        self.assertEqual(row["exit_code"], 0)
        self.assertEqual(row["log"], "done")

    def test_second_address_conflicts(self):
        table, _poster = cluster()
        table.register({"hostname": "alpha", "address": "http://10.0.0.5:9", "cpus": [0, 1]})
        with self.assertRaises(Reject) as conflict:
            table.register({"hostname": "alpha", "address": "http://10.0.0.5:10", "cpus": [0, 1]})
        self.assertEqual(conflict.exception.status, 409)

    def test_kill_failure_keeps_the_record(self):
        table, poster = cluster()
        table.register({"hostname": "alpha", "address": "http://10.0.0.6:9", "cpus": [0, 1]})
        table.submit({"daemons": [{"exec_path": "/bin/probe", "hostname": "alpha"}]})
        table.activate()
        poster.kill_down = True
        with self.assertRaises(Reject) as down:
            table.delete({"daemon_id": "d1"})
        self.assertEqual(down.exception.status, 502)
        self.assertEqual(table.map()["daemons"][0]["state"], "running")


class WireTest(unittest.TestCase):
    def test_register_over_http_and_lose_the_worker(self):
        table = Cluster(ttl=0.4)
        server = serve(table, 0, "127.0.0.1")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.httpd.server_address[1]
        worker = _Worker()
        try:
            post_json(
                f"http://127.0.0.1:{port}/register",
                {"hostname": "alpha", "address": worker.url, "cpus": [0, 1]},
            )
            submitted = post_json(
                f"http://127.0.0.1:{port}/submit",
                {"daemons": [{"exec_path": "/bin/probe", "hostname": "alpha"}]},
            )
            self.assertEqual(submitted[0], 200, submitted[1])
            activated = post_json(f"http://127.0.0.1:{port}/activate", {})
            self.assertEqual(activated[1]["daemons"][0]["state"], "running")
            self.assertEqual(worker.started[0]["cpu"], 1)
            worker.stop()
            deadline = time.monotonic() + 2
            lost = {}
            while time.monotonic() < deadline:
                lost = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/map", timeout=1))
                if lost["daemons"] and lost["daemons"][0]["log"] == "worker lost":
                    break
                time.sleep(0.05)
            self.assertEqual(lost["daemons"][0]["exit_code"], -1)
            self.assertFalse(lost["hosts"][0]["connected"])
        finally:
            worker.stop()
            server.shutdown()


class _Worker:
    def __init__(self):
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode())
                if self.path == "/executable":
                    payload = {"ok": body.get("exec_path") == "/bin/probe"}
                elif self.path == "/start":
                    parent.started.append(body)
                    payload = {"pid": 77}
                else:
                    payload = {"ok": False}
                raw = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, fmt, *args):
                return

        self.started = []
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None


if __name__ == "__main__":
    unittest.main()
