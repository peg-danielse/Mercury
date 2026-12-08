#!/usr/bin/env python3
"""Cluster controller for Mercury workers.

Workers POST /register. The operator POSTs /submit, /activate, and /delete.
GET /map is the daemon table. A worker that stops registering is disconnected
and its running daemons are stored exited with log "worker lost".
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

_ADDRESS = re.compile(r"^http://(\d{1,3}(?:\.\d{1,3}){3}):(\d+)$")
Poster = Callable[[str, dict], tuple[int, dict]]


class Reject(Exception):
    def __init__(self, status: int, error: str):
        super().__init__(error)
        self.status = status
        self.error = error


def post_json(url: str, payload: dict, timeout: float = 2.0) -> tuple[int, dict]:
    data = json.dumps(payload).encode()
    request = urllib.request.Request(url, data=data, method="POST")
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, {"error": str(exc)}
    try:
        parsed = json.loads(raw.decode() or "null")
    except json.JSONDecodeError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    return status, parsed


def valid_address(address: str) -> bool:
    match = _ADDRESS.match(address)
    if match is None:
        return False
    octets = [int(part) for part in match.group(1).split(".")]
    port = int(match.group(2))
    return all(0 <= octet <= 255 for octet in octets) and 1 <= port <= 65535


def valid_hostname(hostname: str) -> bool:
    if not hostname or len(hostname) > 253:
        return False
    return all(32 < ord(char) < 127 and char not in '"\\' for char in hostname)


def valid_exec_path(path: str) -> bool:
    return path.startswith("/") and "\x00" not in path and len(path) <= 4096


@dataclass
class Host:
    hostname: str
    address: str
    cpus: list[int]
    seen: float
    connected: bool = True


@dataclass
class Daemon:
    daemon_id: str
    exec_path: str
    hostname: str
    cpu: int
    state: str
    env: dict[str, str] | None = None
    listen_port: int | None = None
    exit_code: int | None = None
    log: str | None = None
    pid: int | None = None
    error: str | None = None

    def public(self) -> dict:
        row = {
            "daemon_id": self.daemon_id,
            "exec_path": self.exec_path,
            "hostname": self.hostname,
            "cpu": self.cpu,
            "state": self.state,
        }
        if self.env is not None:
            row["env"] = self.env
        if self.listen_port is not None:
            row["listen_port"] = self.listen_port
        if self.state == "running" and self.pid is not None:
            row["pid"] = self.pid
        if self.state == "exited":
            row["exit_code"] = self.exit_code
            row["log"] = self.log or ""
        if self.error:
            row["error"] = self.error
        return row


@dataclass
class Cluster:
    ttl: float = 3.0
    poster: Poster = field(default=post_json)
    hosts: dict[str, Host] = field(default_factory=dict)
    daemons: dict[str, Daemon] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _next_id: int = 1

    def register(self, body: dict, now: float | None = None) -> dict:
        hostname = body.get("hostname")
        address = body.get("address")
        cpus = body.get("cpus")
        if not isinstance(hostname, str) or not valid_hostname(hostname):
            raise Reject(400, "hostname is required")
        if not isinstance(address, str) or not valid_address(address):
            raise Reject(400, "address must be http://IPv4:port")
        parsed = self._cpus(cpus)
        if parsed is None:
            raise Reject(400, "cpus must be a list of cpu numbers")
        now = time.monotonic() if now is None else now
        with self._lock:
            current = self.hosts.get(hostname)
            if current is not None and current.connected and current.address != address:
                raise Reject(409, "hostname already registered")
            self.hosts[hostname] = Host(hostname, address, parsed, now, True)
        return {"ok": True}

    def submit(self, body: dict, now: float | None = None) -> dict:
        rows = body.get("daemons")
        if not isinstance(rows, list) or not rows:
            raise Reject(400, "daemons must be a non-empty list")
        checked: list[tuple[Daemon, str]] = []
        with self._lock:
            self._sweep(now)
            for row in rows:
                checked.append(self._check(row))
        for daemon, address in checked:
            status, reply = self.poster(address.rstrip("/") + "/executable", {"exec_path": daemon.exec_path})
            if status == 0:
                raise Reject(502, "worker did not answer")
            if status != 200 or reply.get("ok") is not True:
                raise Reject(400, "exec_path is not executable on " + daemon.hostname)
        with self._lock:
            for daemon, _address in checked:
                host = self.hosts.get(daemon.hostname)
                if host is None or not host.connected:
                    raise Reject(400, "hostname is not connected")
            stored = []
            for daemon, _address in checked:
                daemon.daemon_id = f"d{self._next_id}"
                self._next_id += 1
                self.daemons[daemon.daemon_id] = daemon
                stored.append(daemon.public())
        return {"daemons": stored}

    def activate(self, now: float | None = None) -> dict:
        with self._lock:
            self._sweep(now)
            claimed = []
            for daemon in self.daemons.values():
                if daemon.state == "pending":
                    host = self.hosts.get(daemon.hostname)
                    if host is None or not host.connected:
                        daemon.state = "exited"
                        daemon.exit_code = -1
                        daemon.log = "worker lost"
                        continue
                    daemon.state = "starting"
                    daemon.error = None
                    claimed.append((daemon.daemon_id, host.address, self._start_body(daemon)))
        for daemon_id, address, payload in claimed:
            status, reply = self.poster(address.rstrip("/") + "/start", payload)
            with self._lock:
                daemon = self.daemons.get(daemon_id)
                if daemon is None or daemon.state != "starting":
                    continue
                pid = reply.get("pid") if status == 200 else None
                if isinstance(pid, int) and pid > 0:
                    daemon.state = "running"
                    daemon.pid = pid
                else:
                    daemon.state = "pending"
                    daemon.error = reply.get("error") if isinstance(reply.get("error"), str) else "start failed"
        with self._lock:
            return {"daemons": [daemon.public() for daemon in self.daemons.values()]}

    def delete(self, body: dict) -> dict:
        daemon_id = body.get("daemon_id")
        if not isinstance(daemon_id, str) or not daemon_id:
            raise Reject(400, "daemon_id is required")
        with self._lock:
            daemon = self.daemons.get(daemon_id)
            if daemon is None:
                raise Reject(404, "no such daemon")
            if daemon.state == "starting":
                raise Reject(409, "start in progress")
            if daemon.state != "running":
                del self.daemons[daemon_id]
                return {"ok": True}
            host = self.hosts.get(daemon.hostname)
            address = host.address if host is not None else ""
        if not address:
            raise Reject(502, "worker did not answer")
        status, _reply = self.poster(address.rstrip("/") + "/kill", {"daemon_id": daemon_id})
        if status == 0:
            raise Reject(502, "worker did not answer")
        with self._lock:
            self.daemons.pop(daemon_id, None)
        return {"ok": True}

    def exited(self, body: dict) -> dict:
        daemon_id = body.get("daemon_id")
        exit_code = body.get("exit_code")
        log = body.get("log", "")
        if not isinstance(daemon_id, str) or not isinstance(exit_code, int) or isinstance(exit_code, bool):
            raise Reject(400, "daemon_id and exit_code are required")
        if not isinstance(log, str):
            raise Reject(400, "log must be a string")
        with self._lock:
            daemon = self.daemons.get(daemon_id)
            if daemon is not None and daemon.state in ("running", "starting"):
                daemon.state = "exited"
                daemon.exit_code = exit_code
                daemon.log = log
                daemon.pid = None
        return {"ok": True}

    def sweep(self, now: float | None = None) -> None:
        with self._lock:
            self._sweep(now)

    def map(self, now: float | None = None) -> dict:
        with self._lock:
            self._sweep(now)
            return {
                "hosts": [
                    {
                        "hostname": host.hostname,
                        "address": host.address,
                        "cpus": host.cpus,
                        "connected": host.connected,
                    }
                    for host in self.hosts.values()
                ],
                "daemons": [daemon.public() for daemon in self.daemons.values()],
            }

    def _sweep(self, now: float | None) -> None:
        now = time.monotonic() if now is None else now
        for host in self.hosts.values():
            if not host.connected or now - host.seen <= self.ttl:
                continue
            host.connected = False
            for daemon in self.daemons.values():
                if daemon.hostname == host.hostname and daemon.state in ("running", "starting"):
                    daemon.state = "exited"
                    daemon.exit_code = -1
                    daemon.log = "worker lost"
                    daemon.pid = None

    def _check(self, row: object) -> tuple[Daemon, str]:
        if not isinstance(row, dict):
            raise Reject(400, "each daemon is an object")
        exec_path = row.get("exec_path")
        hostname = row.get("hostname")
        if not isinstance(exec_path, str) or not valid_exec_path(exec_path):
            raise Reject(400, "exec_path must be an absolute path")
        if not isinstance(hostname, str) or not valid_hostname(hostname):
            raise Reject(400, "hostname is required")
        host = self.hosts.get(hostname)
        if host is None or not host.connected:
            raise Reject(400, "hostname is not connected")
        if len(host.cpus) < 2:
            raise Reject(400, "share of one cpu accepts no daemons")
        worker_cpu = min(host.cpus)
        pool = [cpu for cpu in host.cpus if cpu != worker_cpu]
        cpu = row.get("cpu", min(pool))
        if isinstance(cpu, bool) or not isinstance(cpu, int) or cpu not in pool:
            raise Reject(400, "cpu is not in the daemon pool")
        env = row.get("env")
        if env is not None:
            if not isinstance(env, dict) or any(not isinstance(key, str) or not isinstance(value, str) for key, value in env.items()):
                raise Reject(400, "env must be an object of strings")
        listen_port = row.get("listen_port")
        if listen_port is not None and (
            isinstance(listen_port, bool) or not isinstance(listen_port, int) or not 1 <= listen_port <= 65535
        ):
            raise Reject(400, "listen_port is out of range")
        daemon = Daemon(
            daemon_id="",
            exec_path=exec_path,
            hostname=hostname,
            cpu=cpu,
            state="pending",
            env=env,
            listen_port=listen_port,
        )
        return daemon, host.address

    def _cpus(self, cpus: object) -> list[int] | None:
        if not isinstance(cpus, list) or not cpus or len(cpus) > 4096:
            return None
        parsed: list[int] = []
        for cpu in cpus:
            if isinstance(cpu, bool) or not isinstance(cpu, int) or cpu < 0 or cpu >= 4096 or cpu in parsed:
                return None
            parsed.append(cpu)
        return parsed

    def _start_body(self, daemon: Daemon) -> dict:
        body: dict = {"daemon_id": daemon.daemon_id, "exec_path": daemon.exec_path, "cpu": daemon.cpu}
        if daemon.env is not None:
            body["env"] = daemon.env
        if daemon.listen_port is not None:
            body["listen_port"] = daemon.listen_port
        return body


class Server:
    def __init__(self, cluster: Cluster, httpd: ThreadingHTTPServer, stop: threading.Event, sweep: threading.Thread):
        self.cluster = cluster
        self.httpd = httpd
        self._stop = stop
        self._sweep = sweep

    def serve_forever(self) -> None:
        self.httpd.serve_forever()

    def shutdown(self) -> None:
        self._stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self._sweep.join(timeout=2)


def serve(cluster: Cluster, port: int, listen: str = "127.0.0.1") -> Server:
    cluster_ref = cluster

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            if self.path.split("?", 1)[0] != "/map":
                self._reply(404, {"error": "not found"})
                return
            self._reply(200, cluster_ref.map())

        def do_POST(self) -> None:
            length = self.headers.get("Content-Length")
            if length is None or not length.isdigit() or int(length) > 262144:
                self._reply(400, {"error": "bad content length"})
                return
            try:
                body = json.loads(self.rfile.read(int(length)).decode() or "null")
            except (UnicodeError, json.JSONDecodeError):
                self._reply(400, {"error": "body is not json"})
                return
            if not isinstance(body, dict):
                self._reply(400, {"error": "body must be an object"})
                return
            path = self.path.split("?", 1)[0]
            try:
                if path == "/register":
                    result = cluster_ref.register(body)
                elif path == "/submit":
                    result = cluster_ref.submit(body)
                elif path == "/activate":
                    result = cluster_ref.activate()
                elif path == "/delete":
                    result = cluster_ref.delete(body)
                elif path == "/exited":
                    result = cluster_ref.exited(body)
                else:
                    self._reply(404, {"error": "not found"})
                    return
            except Reject as rejected:
                self._reply(rejected.status, {"error": rejected.error})
                return
            self._reply(200, result)

        def _reply(self, status: int, payload: dict) -> None:
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args) -> None:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    httpd = ThreadingHTTPServer((listen, port), Handler)
    httpd.daemon_threads = True
    stop = threading.Event()

    def sweep_loop() -> None:
        while not stop.wait(0.2):
            cluster.sweep()

    sweep = threading.Thread(target=sweep_loop, daemon=True)
    sweep.start()
    return Server(cluster, httpd, stop, sweep)


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        print("usage: cluster.py <port> [--listen ADDR] [--ttl SECONDS]", file=sys.stderr)
        return 1
    port = int(argv[1])
    listen = "127.0.0.1"
    ttl = 3.0
    index = 2
    while index < len(argv):
        arg = argv[index]
        if arg == "--listen" and index + 1 < len(argv):
            listen = argv[index + 1]
            index += 2
        elif arg == "--ttl" and index + 1 < len(argv):
            ttl = float(argv[index + 1])
            index += 2
        else:
            print("usage: cluster.py <port> [--listen ADDR] [--ttl SECONDS]", file=sys.stderr)
            return 1
    if port < 1 or port > 65535 or ttl <= 0:
        print("invalid port or ttl", file=sys.stderr)
        return 1
    server = serve(Cluster(ttl=ttl), port, listen)
    print(f"cluster listening on {listen}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
