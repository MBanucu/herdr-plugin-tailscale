#!/usr/bin/env python3
"""Tests for the dial-out mode of the herdr Tailscale transport plugin.

Run with: python3 -m unittest discover -s tests -v

Everything runs on loopback with the fake herdr/tailscale shims and a
throwaway echo socket pair standing in for the remote herdr server, so no
tailnet is needed. The loopback bind used here is the documented local-test
exception; production binds to the machine's own tailnet address.
"""

import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bin" / "herdr-tailscale"
HELPER = ROOT / "bin" / "herdr-tailscale-dialout-helper"
FAKE_BIN = ROOT / "tests" / "fake-bin"

spec = importlib.util.spec_from_loader("herdr_tailscale", loader=None)
module = importlib.util.module_from_spec(spec)
module.__dict__["__file__"] = str(SCRIPT)
exec(compile(SCRIPT.read_text(), str(SCRIPT), "exec"), module.__dict__)


class TokenTest(unittest.TestCase):
    def test_token_generation(self):
        tokens = {module.generate_token() for _ in range(50)}
        self.assertEqual(len(tokens), 50)
        for token in tokens:
            self.assertGreaterEqual(len(token), 40)

    def test_token_comparison(self):
        token = module.generate_token()
        self.assertTrue(module.token_matches(token, token))
        self.assertFalse(module.token_matches(token + "x", token))
        self.assertFalse(module.token_matches("wrong", token))
        # Authentication is not optional: empty never matches, on either side.
        self.assertFalse(module.token_matches("", token))
        self.assertFalse(module.token_matches(None, token))
        self.assertFalse(module.token_matches(token, ""))
        self.assertFalse(module.token_matches("", ""))

    def test_bind_validation(self):
        self.assertEqual(module.validate_dialout_bind("100.64.0.1"), "100.64.0.1")
        self.assertEqual(module.validate_dialout_bind("127.0.0.1"), "127.0.0.1")
        for wildcard in ("0.0.0.0", "::"):
            with self.assertRaises(ValueError):
                module.validate_dialout_bind(wildcard)
        with self.assertRaises(ValueError):
            module.validate_dialout_bind("not-an-address")

    def test_self_address_discovery(self):
        status = {"Self": {"HostName": "nixos",
                           "DNSName": "nixos.example.ts.net.",
                           "TailscaleIPs": ["fd7a::1", "100.64.0.1"]}}
        self.assertEqual(module.parse_self(status)["dns_name"],
                         "nixos.example.ts.net")
        self.assertEqual(module.default_dialout_bind(status), "100.64.0.1")
        self.assertIsNone(module.default_dialout_bind({}))

    def test_read_line_keeps_leftover(self):
        left, right = socket.socketpair()
        try:
            right.sendall(b'{"status": "go"}\npayload')
            line, leftover = module.read_line(left)
            self.assertEqual(line, b'{"status": "go"}')
            self.assertEqual(leftover, b"payload")
        finally:
            left.close()
            right.close()


class EchoServer(threading.Thread):
    """A minimal unix-socket echo server standing in for a herdr socket."""

    def __init__(self, path):
        super().__init__(daemon=True)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(path))
        self.listener.listen(16)

    def run(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._echo, args=(client,),
                             daemon=True).start()

    @staticmethod
    def _echo(client):
        try:
            while True:
                data = client.recv(65536)
                if not data:
                    break
                client.sendall(data)
        except OSError:
            pass
        finally:
            client.close()


class DialoutLifecycleTest(unittest.TestCase):
    """addmachine + listener + helper against an echo socket pair."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.base = base
        self.remote_dir = base / "remote"
        self.remote_dir.mkdir()
        self.api = EchoServer(self.remote_dir / "herdr.sock")
        self.client = EchoServer(self.remote_dir / "herdr-client.sock")
        self.api.start()
        self.client.start()
        self.env = dict(os.environ)
        self.env.update({
            "HERDR_PLUGIN_STATE_DIR": str(base / "state"),
            "HERDR_PLUGIN_CONFIG_DIR": str(base / "config"),
            "HERDR_TAILSCALE_MACHINES_DIR": str(base / "machines"),
            "HERDR_TAILSCALE_BIN": str(FAKE_BIN / "tailscale"),
            "HERDR_BIN_PATH": str(FAKE_BIN / "herdr-stub"),
            "FAKE_HERDR_CATALOG": str(base / "catalog.json"),
        })
        self.helper = None

    def tearDown(self):
        self.stop_helper()
        subprocess.run([sys.executable, str(SCRIPT), "machine-teardown", "muse"],
                       env=self.env, capture_output=True)
        self.tmp.cleanup()

    def run_plugin(self, *argv):
        return subprocess.run([sys.executable, str(SCRIPT), *argv],
                              env=self.env, capture_output=True, text=True,
                              timeout=60)

    def addmachine(self, *extra):
        return self.run_plugin(
            "addmachine", "muse", "--mode", "dialout",
            "--dialout-bind", "127.0.0.1", "--dialout-port", "0", *extra)

    def start_helper(self, port, token):
        token_file = self.base / "helper-token"
        token_file.write_text(token + "\n")
        self.helper = subprocess.Popen(
            [sys.executable, str(HELPER), "--connect", f"127.0.0.1:{port}",
             "--token-file", str(token_file),
             "--api-socket", str(self.remote_dir / "herdr.sock"),
             "--pool", "2"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return self.helper

    def stop_helper(self):
        if self.helper is not None and self.helper.poll() is None:
            self.helper.terminate()
            try:
                self.helper.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.helper.kill()
        self.helper = None

    def status(self):
        path = Path(self.env["HERDR_PLUGIN_STATE_DIR"]) / "muse.status.json"
        return json.loads(path.read_text())

    def wait_for(self, predicate, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.1)
        return predicate()

    def echo_through(self, local_path, payload=b"ping"):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(str(local_path))
            sock.sendall(payload)
            received = b""
            while len(received) < len(payload):
                chunk = sock.recv(len(payload) - len(received))
                if not chunk:
                    break
                received += chunk
            return received

    def test_dialout_lifecycle(self):
        result = self.addmachine()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        token_match = re.search(r"panes\): (\S+)", result.stdout)
        self.assertIsNotNone(token_match, result.stdout)
        token = token_match.group(1)
        port = int(re.search(r"waiting on 127\.0\.0\.1:(\d+)",
                             result.stdout).group(1))
        local = Path(self.env["HERDR_TAILSCALE_MACHINES_DIR"]) / "muse" / "herdr.sock"
        self.assertTrue(local.exists())
        self.assertTrue((local.parent / "herdr-client.sock").exists())
        # The token file is owner-only.
        token_file = Path(self.env["HERDR_PLUGIN_STATE_DIR"]) / "muse.dialout-token"
        self.assertEqual(oct(token_file.stat().st_mode & 0o777), "0o600")
        # Registered with plugin attribution.
        catalog = json.loads((self.base / "catalog.json").read_text())
        self.assertEqual(catalog[0]["label"], "muse")
        self.assertEqual(catalog[0]["plugin"], "tailscale")

        # A wrong or missing token is rejected; the right one is accepted.
        for hello in ({"token": "wrong", "role": "api"},
                      {"role": "api"},
                      {"token": token, "role": "bogus"}):
            with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
                conn.sendall(json.dumps(hello).encode() + b"\n")
                self.assertIn(b"rejected", conn.recv(4096))
        self.assertTrue(self.wait_for(
            lambda: self.status().get("helper_rejected", 0) >= 3))

        # Health before the helper connects says so, with no last connection.
        health = self.run_plugin("machine-health", "muse")
        self.assertIn("is not connected", health.stdout)
        self.assertIn("last connected never", health.stdout)

        with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
            conn.sendall(json.dumps({"token": token, "role": "api"}).encode() + b"\n")
            self.assertIn(b"ready", conn.recv(4096))

        # The helper dials in and both sockets splice end to end.
        self.start_helper(port, token)
        self.assertTrue(self.wait_for(
            lambda: self.status().get("helper_idle", {}).get("api", 0) >= 1
            and self.status().get("helper_idle", {}).get("client", 0) >= 1))
        self.assertEqual(self.echo_through(local, b"api-ping"), b"api-ping")
        self.assertEqual(
            self.echo_through(local.parent / "herdr-client.sock", b"client-ping"),
            b"client-ping")
        health = self.run_plugin("machine-health", "muse")
        self.assertIn("is connected", health.stdout)
        self.assertNotIn("never", health.stdout)

        # Re-invoking addmachine repairs in place: same registration, the
        # token is neither changed nor shown again.
        again = self.addmachine()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertNotIn(token, again.stdout)
        self.assertIn("not shown again", again.stdout)
        self.assertEqual(len(json.loads((self.base / "catalog.json").read_text())), 1)
        self.assertEqual(self.echo_through(local, b"still-up"), b"still-up")

        # Killing the helper is noticed, and health remembers when it was
        # last connected.
        self.stop_helper()
        self.assertTrue(self.wait_for(
            lambda: not self.status().get("helper_connected")),
            f"status after helper kill: {self.status()}")
        health = self.run_plugin("machine-health", "muse")
        self.assertIn("is not connected", health.stdout)
        self.assertNotIn("never", health.stdout)

        # The helper reconnecting restores the bridge.
        self.start_helper(port, token)
        self.assertTrue(self.wait_for(
            lambda: self.status().get("helper_idle", {}).get("api", 0) >= 1),
            f"status after helper restart: {self.status()}")
        self.assertEqual(self.echo_through(local, b"recovered"), b"recovered")
        self.stop_helper()

        # Teardown stops the listener and removes sockets and token.
        down = self.run_plugin("machine-teardown", "muse")
        self.assertEqual(down.returncode, 0, down.stdout + down.stderr)
        self.assertTrue(self.wait_for(lambda: not local.exists()))
        self.assertFalse((local.parent / "herdr-client.sock").exists())
        self.assertFalse(token_file.exists())
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=2)
        health = self.run_plugin("machine-health", "muse")
        self.assertIn("no tailscale bridge", health.stdout)

    def test_wildcard_bind_is_refused(self):
        result = self.run_plugin("addmachine", "muse", "--mode", "dialout",
                                 "--dialout-bind", "0.0.0.0")
        self.assertEqual(result.returncode, 2)
        self.assertIn("wildcard", result.stderr)

    def test_helper_requires_a_token(self):
        env = dict(os.environ)
        env.pop("HERDR_TAILSCALE_DIALOUT_TOKEN", None)
        result = subprocess.run(
            [sys.executable, str(HELPER), "--connect", "127.0.0.1:1"],
            env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertIn("no unauthenticated mode", result.stderr)

    def test_helper_with_wrong_token_exits(self):
        result = self.addmachine()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        port = int(re.search(r"waiting on 127\.0\.0\.1:(\d+)",
                             result.stdout).group(1))
        token_file = self.base / "wrong-token"
        token_file.write_text("not-the-token\n")
        helper = subprocess.run(
            [sys.executable, str(HELPER), "--connect", f"127.0.0.1:{port}",
             "--token-file", str(token_file),
             "--api-socket", str(self.remote_dir / "herdr.sock")],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(helper.returncode, 1)
        self.assertIn("rejected the token", helper.stderr)


class ProxyConnectTest(unittest.TestCase):
    """The helper can reach the listener through an HTTP CONNECT proxy."""

    def test_connect_bridge_through_proxy(self):
        helper_spec = importlib.util.spec_from_loader("dialout_helper",
                                                      loader=None)
        helper = importlib.util.module_from_spec(helper_spec)
        helper.__dict__["__file__"] = str(HELPER)
        exec(compile(HELPER.read_text(), str(HELPER), "exec"),
             helper.__dict__)

        # Echo target standing in for the listener.
        target = socket.socket()
        target.bind(("127.0.0.1", 0))
        target.listen(1)
        target_port = target.getsockname()[1]

        def serve_target():
            conn, _ = target.accept()
            data = conn.recv(4096)
            conn.sendall(b"echo:" + data)
            conn.close()
            target.close()

        # Fake CONNECT proxy: parses the request, dials the target, splices.
        proxy = socket.socket()
        proxy.bind(("127.0.0.1", 0))
        proxy.listen(1)
        proxy_port = proxy.getsockname()[1]
        seen = {}

        def serve_proxy():
            conn, _ = proxy.accept()
            request = b""
            while b"\r\n\r\n" not in request:
                request += conn.recv(4096)
            seen["request"] = request.decode()
            upstream = socket.create_connection(("127.0.0.1", target_port))
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            helper.splice_sockets(conn, upstream)
            proxy.close()

        threads = [threading.Thread(target=serve_target, daemon=True),
                   threading.Thread(target=serve_proxy, daemon=True)]
        for thread in threads:
            thread.start()
        sock, leftover = helper.connect_bridge(
            "100.103.74.100", target_port,
            proxy=f"http://user:pass@127.0.0.1:{proxy_port}")
        self.assertEqual(leftover, b"")
        sock.sendall(b"ping")
        self.assertEqual(sock.recv(4096), b"echo:ping")
        sock.close()
        for thread in threads:
            thread.join(timeout=5)
        self.assertIn(f"CONNECT 100.103.74.100:{target_port}", seen["request"])
        self.assertIn("Proxy-Authorization: Basic ", seen["request"])

    def test_connect_bridge_proxy_refusal(self):
        helper_spec = importlib.util.spec_from_loader("dialout_helper2",
                                                      loader=None)
        helper = importlib.util.module_from_spec(helper_spec)
        helper.__dict__["__file__"] = str(HELPER)
        exec(compile(HELPER.read_text(), str(HELPER), "exec"),
             helper.__dict__)
        proxy = socket.socket()
        proxy.bind(("127.0.0.1", 0))
        proxy.listen(1)
        proxy_port = proxy.getsockname()[1]

        def refuse():
            conn, _ = proxy.accept()
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            conn.close()
            proxy.close()

        thread = threading.Thread(target=refuse, daemon=True)
        thread.start()
        with self.assertRaises(ConnectionError):
            helper.connect_bridge(
                "100.103.74.100", 47831,
                proxy=f"http://127.0.0.1:{proxy_port}")
        thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
