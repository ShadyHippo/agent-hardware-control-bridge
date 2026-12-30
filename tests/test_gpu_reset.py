"""Simulated-sysfs tests for the fixed GPU reset path.

Nothing here touches real /sys or the real B580: server.SYSFS is pointed at a
temporary tree and sysfs writes are intercepted to emulate kernel behaviour.
Run from the repo root with:  python3 -m unittest discover -s tests
"""
import errno
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import server  # noqa: E402


class GpuResetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gpu-reset-test-")
        self.sysroot = os.path.join(self.tmp, "sys")
        self.devs = os.path.join(self.sysroot, "bus", "pci", "devices")
        self.drvdir = os.path.join(self.sysroot, "bus", "pci", "drivers", "xe")
        self.rootdev = os.path.join(
            self.sysroot, "devices", "pci0000:00", "0000:00:03.1")
        self.realdev = os.path.join(self.rootdev, "0000:0a:00.0")
        for d in (self.devs, self.drvdir, self.realdev,
                  os.path.join(self.realdev, "drm", "card1"),
                  os.path.join(self.realdev, "drm", "renderD129"),
                  self.rootdev):
            os.makedirs(d, exist_ok=True)
        for name, value in (("vendor", "0x8086"), ("device", "0xe20b"),
                            ("power_state", "D0"), ("reset_method", "")):
            with open(os.path.join(self.realdev, name), "w") as f:
                f.write(value + "\n")
        os.symlink(self.realdev,
                   os.path.join(self.devs, "0000:0a:00.0"))
        os.symlink(self.rootdev,
                   os.path.join(self.devs, "0000:00:03.1"))
        os.symlink(self.drvdir, os.path.join(self.realdev, "driver"))
        with open(os.path.join(self.rootdev, "reset_subordinate"), "w") as f:
            f.write("0\n")
        for name in ("bind", "unbind"):
            open(os.path.join(self.drvdir, name), "w").close()

        self._orig = (server.SYSFS, server.GPU_RESET_SETTLE,
                      server.GPU_RESET_COOLDOWN, server.GPU_RESET_TIMEOUT,
                      server._write_sysfs, server._sysfs_writable,
                      server._GPU_LAST_RESET, server._GPU_STUCK,
                      server._GPU_STUCK_SINCE, server._GPU_ACTIVE_STEP,
                      server._GPU_RESET_STARTED, server._GPU_STEPS)
        server.SYSFS = self.sysroot
        server.GPU_RESET_SETTLE = 0.01
        server.GPU_RESET_COOLDOWN = 60
        server.GPU_RESET_TIMEOUT = 90
        server._GPU_LAST_RESET = None
        server._GPU_STUCK = False
        server._GPU_STUCK_SINCE = None
        server._GPU_ACTIVE_STEP = None
        server._GPU_RESET_STARTED = None
        server._GPU_STEPS = None
        server.AUDIT.clear()

        self.events = []
        self.orig_write = server._write_sysfs

    def tearDown(self):
        (server.SYSFS, server.GPU_RESET_SETTLE, server.GPU_RESET_COOLDOWN,
         server.GPU_RESET_TIMEOUT, server._write_sysfs,
         server._sysfs_writable, server._GPU_LAST_RESET, server._GPU_STUCK,
         server._GPU_STUCK_SINCE, server._GPU_ACTIVE_STEP,
         server._GPU_RESET_STARTED, server._GPU_STEPS) = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fake_write(self, fail_reset=False):
        reset_path = os.path.realpath(
            os.path.join(self.rootdev, "reset_subordinate"))
        unbind = os.path.join(self.drvdir, "unbind")
        bind = os.path.join(self.drvdir, "bind")
        driver = os.path.join(self.realdev, "driver")

        def write(path, value):
            self.events.append((os.path.basename(path), value.strip()))
            if fail_reset and os.path.realpath(path) == reset_path:
                raise OSError(errno.EROFS, "Read-only file system", path)
            self.orig_write(path, value)
            if path == unbind:
                os.unlink(driver)
            elif path == bind and not os.path.islink(driver):
                os.symlink(self.drvdir, driver)
        return write

    def serve(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd.server_address[1]

    def request(self, port, method, path, body=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", data=body, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_real_sysfs_writable_probe(self):
        writable = os.path.join(self.tmp, "writable")
        with open(writable, "w") as f:
            f.write("x")
        ok, err = server._sysfs_writable(writable)
        self.assertEqual((ok, err), (True, None))
        ok, err = server._sysfs_writable(os.path.join(self.tmp, "missing"))
        self.assertFalse(ok)
        self.assertEqual(err.errno, errno.ENOENT)
        ok, err = server._sysfs_writable(self.tmp)
        self.assertFalse(ok)
        self.assertEqual(err.errno, errno.EISDIR)

    def test_readonly_sysfs_is_refused_before_unbind(self):
        reset_path = os.path.realpath(
            os.path.join(self.rootdev, "reset_subordinate"))
        orig_probe = server._sysfs_writable

        def probe(path):
            if os.path.realpath(path) == reset_path:
                return False, OSError(errno.EROFS, "Read-only file system",
                                      path)
            return orig_probe(path)

        server._sysfs_writable = probe

        def no_writes(path, value):
            raise AssertionError(f"preflight allowed write to {path}")

        server._write_sysfs = no_writes
        port = self.serve()

        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 412)
        self.assertEqual(body["code"], "config_error")
        self.assertIn("not writable", body["error"])
        self.assertTrue(os.path.islink(
            os.path.join(self.realdev, "driver")))

        code, status = self.request(port, "GET", "/gpu/status")
        self.assertEqual(code, 200)
        self.assertFalse(status["sysfs_writable"]["reset_subordinate"])
        self.assertTrue(status["bound"])

    def test_failed_reset_rebinds_driver(self):
        server._write_sysfs = self.fake_write(fail_reset=True)
        port = self.serve()

        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 500)
        self.assertEqual(body["code"], "reset_failed")
        names = [s["step"] for s in body["steps"]]
        self.assertEqual(names, ["unbind", "wait_unbind",
                                 "reset_subordinate", "rollback_bind"])
        self.assertTrue(body["steps"][-1]["ok"])
        self.assertTrue(os.path.islink(
            os.path.join(self.realdev, "driver")))
        self.assertEqual(self.events, [
            ("unbind", "0000:0a:00.0"),
            ("reset_subordinate", "1"),
            ("bind", "0000:0a:00.0"),
        ])

    def test_failed_rollback_is_reported(self):
        server._write_sysfs = self.fake_write(fail_reset=True)
        port = self.serve()
        with mock.patch.object(
                server, "_bind_with_retry",
                side_effect=OSError(errno.EIO, "bind failed")):
            code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 500)
        names = [s["step"] for s in body["steps"]]
        self.assertEqual(names, ["unbind", "wait_unbind",
                                 "reset_subordinate", "rollback_bind"])
        self.assertFalse(body["steps"][-1]["ok"])
        self.assertIn("bind failed", body["steps"][-1]["error"])
        self.assertFalse(os.path.islink(
            os.path.join(self.realdev, "driver")))

    def test_stuck_timeout_does_not_rollback(self):
        started = threading.Event()
        done = threading.Event()
        reset_path = os.path.realpath(
            os.path.join(self.rootdev, "reset_subordinate"))
        unbind = os.path.join(self.drvdir, "unbind")
        driver = os.path.join(self.realdev, "driver")

        def write(path, value):
            self.events.append((os.path.basename(path), value.strip()))
            if path == unbind:
                self.orig_write(path, value)
                os.unlink(driver)
            elif os.path.realpath(path) == reset_path:
                started.set()
                while not server._GPU_STUCK:
                    threading.Event().wait(0.01)
                done.set()
                raise OSError(errno.EIO, "late failure", path)
            else:
                self.orig_write(path, value)

        server._write_sysfs = write
        server.GPU_RESET_TIMEOUT = 0.1
        port = self.serve()

        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 504)
        self.assertEqual(body["code"], "stuck")
        self.assertTrue(started.wait(2))
        self.assertTrue(done.wait(2))
        # Give the worker's except block time to run, then verify no bind.
        threading.Event().wait(0.2)
        self.assertFalse(any(name == "bind" for name, _ in self.events))
        self.assertFalse(os.path.islink(driver))

    def test_rollback_refuses_other_driver_link(self):
        other = os.path.join(self.sysroot, "bus", "pci", "drivers", "other")
        os.makedirs(other, exist_ok=True)
        reset_path = os.path.realpath(
            os.path.join(self.rootdev, "reset_subordinate"))
        unbind = os.path.join(self.drvdir, "unbind")
        driver = os.path.join(self.realdev, "driver")

        def write(path, value):
            self.events.append((os.path.basename(path), value.strip()))
            if path == unbind:
                self.orig_write(path, value)
                os.unlink(driver)
            elif os.path.realpath(path) == reset_path:
                os.symlink(other, driver)
                raise OSError(errno.EROFS, "Read-only file system", path)
            else:
                self.orig_write(path, value)

        server._write_sysfs = write
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 500)
        names = [s["step"] for s in body["steps"]]
        self.assertEqual(names, ["unbind", "wait_unbind",
                                 "reset_subordinate", "rollback_bind"])
        self.assertFalse(body["steps"][-1]["ok"])
        self.assertIn("other, not xe", body["steps"][-1]["error"])
        self.assertFalse(any(name == "bind" for name, _ in self.events))

    def test_failure_after_bus_reset_does_not_rollback(self):
        server._write_sysfs = self.fake_write()
        port = self.serve()
        with mock.patch.object(
                server, "_bind_with_retry",
                side_effect=OSError(errno.EIO, "bind failed")):
            code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 500)
        names = [s["step"] for s in body["steps"]]
        self.assertEqual(names, ["unbind", "wait_unbind",
                                 "reset_subordinate", "settle", "bind"])
        self.assertNotIn("rollback_bind", names)

    def test_tokenless_reset_succeeds(self):
        server._write_sysfs = self.fake_write()
        port = self.serve()

        code, status = self.request(port, "GET", "/gpu/status")
        self.assertEqual(code, 200)
        self.assertTrue(all(status["sysfs_writable"].values()))

        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(self.events, [
            ("unbind", "0000:0a:00.0"),
            ("reset_subordinate", "1"),
            ("bind", "0000:0a:00.0"),
        ])

        code, audit = self.request(port, "GET", "/audit")
        self.assertEqual(code, 200)
        self.assertTrue(any(a["action"] == "gpu_reset" and a["ok"]
                            for a in audit))


if __name__ == "__main__":
    unittest.main()
