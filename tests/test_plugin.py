#!/usr/bin/env python3
"""Unit and integration tests for the herdr Tailscale transport plugin.

Run with: python3 -m unittest discover -s tests -v

The integration test uses the fake tailscale/ssh shims in tests/fake-bin and
a throwaway unix-socket echo pair standing in for a peer herdr server, so it
needs neither a tailnet nor a herdr binary. The end-to-end test against a
real herdr core is a manual procedure documented in the README.
"""

import importlib.util
import json
import os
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
FAKE_BIN = ROOT / "tests" / "fake-bin"

spec = importlib.util.spec_from_loader("herdr_tailscale", loader=None)
module = importlib.util.module_from_spec(spec)
module.__dict__["__file__"] = str(SCRIPT)
exec(compile(SCRIPT.read_text(), str(SCRIPT), "exec"), module.__dict__)


class HelpersTest(unittest.TestCase):
    def test_client_socket_derivation(self):
        self.assertEqual(
            module.client_socket_path("/x/machines/nixos/herdr.sock"),
            Path("/x/machines/nixos/herdr-client.sock"))
        self.assertEqual(
            module.client_socket_path("/tmp/custom-api"),
            Path("/tmp/custom-api-client.sock"))
        self.assertEqual(
            module.client_socket_path("~/.config/herdr/herdr.sock"),
            Path("~/.config/herdr/herdr-client.sock"))

    def test_sanitize_label(self):
        self.assertEqual(module.sanitize_label("NixOS Box!"), "nixos-box")
        self.assertEqual(module.sanitize_label(""), "tailnet-peer")

    def test_parse_and_find_peers(self):
        status = {"Peer": {"k": {
            "HostName": "nixos", "DNSName": "nixos.example.ts.net.",
            "TailscaleIPs": ["100.64.0.2"], "Online": True, "OS": "linux"}}}
        peers = module.parse_peers(status)
        self.assertEqual(len(peers), 1)
        self.assertEqual(peers[0]["dns_name"], "nixos.example.ts.net")
        self.assertIsNotNone(module.find_peer(peers, "nixos"))
        self.assertIsNotNone(module.find_peer(peers, "100.64.0.2"))
        self.assertIsNone(module.find_peer(peers, "phone"))

    def test_ssh_command_forwards_both_sockets(self):
        entry = {"local_socket": "/home/u/.local/share/herdr/machines/nixos/herdr.sock",
                 "remote_socket": "~/.config/herdr/herdr.sock",
                 "ssh_target": "michael@nixos.example.ts.net"}
        cmd = module.build_ssh_command(entry)
        self.assertIn(
            "/home/u/.local/share/herdr/machines/nixos/herdr.sock:~/.config/herdr/herdr.sock",
            cmd)
        self.assertIn(
            "/home/u/.local/share/herdr/machines/nixos/herdr-client.sock:~/.config/herdr/herdr-client.sock",
            cmd)
        self.assertEqual(cmd[-1], "michael@nixos.example.ts.net")


class EchoServer(threading.Thread):
    """A minimal unix-socket echo server standing in for a peer herdr socket."""

    def __init__(self, path):
        super().__init__(daemon=True)
        self.path = str(path)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen(8)

    def run(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._echo, args=(client,), daemon=True).start()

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


class BridgeLifecycleTest(unittest.TestCase):
    """Supervisor + fake ssh + fake tailscale against an echo socket pair."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.peer_dir = base / "peer"
        self.peer_dir.mkdir()
        self.api = EchoServer(self.peer_dir / "herdr.sock")
        self.client = EchoServer(self.peer_dir / "herdr-client.sock")
        self.api.start()
        self.client.start()
        self.env = dict(os.environ)
        self.env.update({
            "HERDR_PLUGIN_STATE_DIR": str(base / "state"),
            "HERDR_PLUGIN_CONFIG_DIR": str(base / "config"),
            "HERDR_TAILSCALE_MACHINES_DIR": str(base / "machines"),
            "HERDR_TAILSCALE_BIN": str(FAKE_BIN / "tailscale"),
            "HERDR_TAILSCALE_SSH_BIN": str(FAKE_BIN / "ssh"),
            "HERDR_BIN_PATH": str(FAKE_BIN / "herdr-stub"),
        })
        self.catalog = base / "catalog.json"
        self.env["FAKE_HERDR_CATALOG"] = str(self.catalog)

    def tearDown(self):
        subprocess.run([sys.executable, str(SCRIPT), "machine-teardown", "nixos"],
                       env=self.env, capture_output=True)
        self.tmp.cleanup()

    def run_plugin(self, *argv, extra_env=None):
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run([sys.executable, str(SCRIPT), *argv],
                              env=env, capture_output=True, text=True, timeout=60)

    def test_addmachine_health_teardown(self):
        result = self.run_plugin(
            "addmachine", "nixos", "--user", "michael",
            "--remote-socket", str(self.peer_dir / "herdr.sock"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        local = Path(self.env["HERDR_TAILSCALE_MACHINES_DIR"]) / "nixos" / "herdr.sock"
        self.assertTrue(local.exists())
        self.assertTrue((local.parent / "herdr-client.sock").exists())
        # Data really flows through the bridge to the peer socket pair.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(str(local))
            sock.sendall(b"ping")
            self.assertEqual(sock.recv(4), b"ping")
        # The machine was registered with plugin attribution.
        catalog = json.loads(self.catalog.read_text())
        self.assertEqual(catalog[0]["label"], "nixos")
        self.assertEqual(catalog[0]["plugin"], "tailscale")
        # Re-invoking is idempotent.
        again = self.run_plugin(
            "addmachine", "nixos", "--user", "michael",
            "--remote-socket", str(self.peer_dir / "herdr.sock"))
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(len(json.loads(self.catalog.read_text())), 1)
        # Health prints exactly one line.
        health = self.run_plugin("machine-health", "nixos")
        self.assertEqual(health.returncode, 0)
        self.assertEqual(len(health.stdout.strip().splitlines()), 1)
        # Teardown stops the supervisor and removes the sockets.
        down = self.run_plugin("machine-teardown", "nixos")
        self.assertEqual(down.returncode, 0)
        deadline = time.time() + 5
        while time.time() < deadline and local.exists():
            time.sleep(0.1)
        self.assertFalse(local.exists())
        health = self.run_plugin("machine-health", "nixos")
        self.assertIn("no tailscale bridge", health.stdout)



if __name__ == "__main__":
    unittest.main()
