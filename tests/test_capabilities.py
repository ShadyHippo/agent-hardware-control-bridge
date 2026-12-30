"""Tokenless capability discovery tests (no hardware access)."""
import json
import os
import sys
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import server  # noqa: E402


class CapabilitiesTest(unittest.TestCase):
    def setUp(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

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
        self.assertEqual(body["health"], "/health")

        caps = {c["name"]: c for c in body["capabilities"]}
        self.assertIn("optical_drives", caps)
        self.assertIn("gpu_status", caps)
        self.assertIn("gpu_reset", caps)

        optical = caps["optical_drives"]
        self.assertIn("drive.tray.open", optical["actions"])
        self.assertIn("GET /drives", optical["endpoints"])
        self.assertEqual(optical["limits"]["optical_block_major"], 11)
        self.assertIn("dvd4x", optical["limits"]["presets_kbps"])
        self.assertIn("0x28", optical["limits"]["scsi_readonly_opcodes"])

        reset = caps["gpu_reset"]["limits"]
        self.assertEqual(reset["fixed_bdf"], server.GPU_BDF)
        self.assertEqual(reset["fixed_root_port"], server.GPU_ROOT_PORT)
        self.assertEqual(reset["expected_device"], "0x8086:0xe20b")
        self.assertTrue(reset["single_flight"])
        self.assertEqual(reset["cooldown_s"], server.GPU_RESET_COOLDOWN)
        self.assertEqual(reset["timeout_s"], server.GPU_RESET_TIMEOUT)

    def test_health_keeps_legacy_fields_and_links_capabilities(self):
        code, body = self.get("/health")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertIn("drives", body)
        self.assertIn("pinned", body)
        self.assertEqual(body["service"], "agent-hardware-control-bridge")
        self.assertEqual(body["version"], server.VERSION)
        self.assertEqual(body["capabilities"], "/capabilities")


if __name__ == "__main__":
    unittest.main()
