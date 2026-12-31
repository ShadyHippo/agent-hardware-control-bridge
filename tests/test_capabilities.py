"""Tokenless capability discovery tests (no hardware access)."""
import json
import os
import socket
import sys
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import server  # noqa: E402


class CapabilitiesTest(unittest.TestCase):
    def setUp(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as resp:
            return resp.status, json.loads(resp.read())

    def test_capabilities_manifest_is_tokenless_and_complete(self):
        code, body = self.get("/capabilities")
        self.assertEqual(code, 200)
        self.assertEqual(body["schema"], "capabilities/v1")
        self.assertEqual(body["service"], "agent-hardware-control-bridge")
        self.assertTrue(body["version"])
        self.assertEqual(body["auth"], {"required": False, "scheme": "none"})
        self.assertTrue(body["trusted_network_only"])
        self.assertIn("never publish port 9000", body["warning"])
        self.assertEqual(body["health"], "/health")

        caps = {c["name"]: c for c in body["capabilities"]}
        self.assertIn("optical_drives", caps)
        self.assertIn("gpu_status", caps)
        self.assertIn("gpu_reset", caps)
        self.assertIn("gpu_recover", caps)
        self.assertIn("gpu_unblock", caps)
        self.assertEqual(body["version"], server.VERSION)

        optical = caps["optical_drives"]
        self.assertIn("drive.tray.open", optical["actions"])
        self.assertIn("GET /drives", optical["endpoints"])
        self.assertEqual(optical["limits"]["optical_block_major"], 11)
        self.assertIn("dvd4x", optical["limits"]["presets_kbps"])
        self.assertIn("0x28", optical["limits"]["scsi_readonly_opcodes"])

        status = caps["gpu_status"]["limits"]
        self.assertEqual(status["discovery"], "pci_id_under_root_port")
        self.assertEqual(status["configured_bdf"], server.GPU_BDF or None)
        self.assertEqual(status["root_port"], server.GPU_ROOT_PORT)
        self.assertEqual(status["expected_device"], "0x8086:0xe20b")
        self.assertTrue(status["dynamic_bdf"])

        reset = caps["gpu_reset"]["limits"]
        self.assertEqual(reset["mode"], "quick_tier1")
        self.assertEqual(reset["configured_bdf"], server.GPU_BDF or None)
        self.assertEqual(reset["fixed_root_port"], server.GPU_ROOT_PORT)
        self.assertEqual(reset["expected_device"], "0x8086:0xe20b")
        self.assertTrue(reset["single_flight"])
        self.assertEqual(reset["cooldown_s"], server.GPU_RESET_COOLDOWN)
        self.assertEqual(reset["timeout_s"], server.GPU_RESET_TIMEOUT)
        self.assertTrue(reset["persistent_state"])
        self.assertTrue(reset["refuses_small_bar"])

        recover = caps["gpu_recover"]["limits"]
        self.assertEqual(recover["mode"], "tiered_live")
        self.assertTrue(recover["dynamic_bdf"])
        self.assertTrue(recover["may_remove_readd_root_port"])
        self.assertTrue(recover["requires_16g_rebar"])
        self.assertEqual(recover["manual_required_http"], 503)
        self.assertEqual(caps["gpu_unblock"]["limits"]["requires_no_body"],
                         True)

    def test_health_keeps_legacy_fields_and_links_capabilities(self):
        code, body = self.get("/health")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertIn("drives", body)
        self.assertIn("pinned", body)
        self.assertEqual(body["service"], "agent-hardware-control-bridge")
        self.assertEqual(body["version"], server.VERSION)
        self.assertEqual(body["capabilities"], "/capabilities")


    def test_speed_probe_body_validation(self):
        calls = []

        def fake_matrix(dev, kbps):
            calls.append((dev, kbps))
            return kbps, [{"variant": "v", "ok": True}]

        with mock.patch.object(server, "resolve_dev",
                               return_value="/dev/sr0"), \
                mock.patch.object(server, "speed_matrix",
                                  side_effect=fake_matrix):
            req = urllib.request.Request(
                self.base + "/drive/0/speed/probe", data=b"{}",
                method="POST")
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read())
            self.assertEqual(body["device"], "/dev/sr0")
            self.assertEqual(body["kbps"], server.PRESETS["dvd4x"])
            self.assertEqual(calls, [("/dev/sr0", server.PRESETS["dvd4x"])])

            def raw_post(extra_headers, body=b""):
                payload = (b"POST /drive/0/speed/probe HTTP/1.1\r\n"
                           b"Host: 127.0.0.1\r\n" + extra_headers +
                           b"\r\n" + body)
                with socket.create_connection(("127.0.0.1", self.port),
                                              timeout=5) as sock:
                    sock.sendall(payload)
                    data = b""
                    while True:
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                return int(data.split(b" ", 2)[1])

            self.assertEqual(
                raw_post(b"Content-Length: 1\r\n", b"{"), 400)
            self.assertEqual(
                raw_post(b"Transfer-Encoding: chunked\r\n",
                         b"2\r\n{}\r\n0\r\n\r\n"), 400)
            self.assertEqual(
                raw_post(b"Content-Length: 9000\r\n", b"x" * 9000), 400)


if __name__ == "__main__":
    unittest.main()
