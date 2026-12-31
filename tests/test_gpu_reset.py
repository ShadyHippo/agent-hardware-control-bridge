"""Simulated-sysfs tests for dynamic B580 discovery and tiered recovery.

Nothing here touches real /sys or the real B580: server.SYSFS points at a
temporary tree, PCI config space is a regular 4 KiB file, and sysfs writes are
intercepted to emulate kernel hotplug/rebind behaviour.
Run from repo root with:  python3 -m unittest discover -s tests
"""
import errno
import json
import os
import shutil
import socket
import stat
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


def _put(buf, offset, value, size):
    buf[offset:offset + size] = int(value).to_bytes(size, "little")


def _get(buf, offset, size):
    return int.from_bytes(buf[offset:offset + size], "little")


class GpuFixture:
    """A fake PCI root port + B580 tree under a temporary sysfs root."""

    def __init__(self, tmp, bdf="0000:12:00.0", next_bdf="0000:14:00.0"):
        self.tmp = tmp
        self.sysroot = os.path.join(tmp, "sys")
        self.devs = os.path.join(self.sysroot, "bus", "pci", "devices")
        self.drvdir = os.path.join(self.sysroot, "bus", "pci", "drivers", "xe")
        self.rescan = os.path.join(self.sysroot, "bus", "pci", "rescan")
        self.dev_dri = os.path.join(tmp, "dev-dri")
        self.state_dir = os.path.join(tmp, "state")
        self.state_file = os.path.join(self.state_dir, "state.json")
        self.root_bdf = "0000:00:03.1"
        self.root_base = os.path.join(
            self.sysroot, "devices", "pci0000:00", self.root_bdf)
        for d in (self.devs, self.drvdir, self.dev_dri, self.state_dir,
                  os.path.join(self.sysroot, "class", "drm")):
            os.makedirs(d, exist_ok=True)
        for name in ("bind", "unbind"):
            open(os.path.join(self.drvdir, name), "w").close()
        with open(self.rescan, "w") as f:
            f.write("0\n")
        self.events = []
        self.orig_write = server._write_sysfs
        self.next_bdf = next_bdf
        self.fail_reset = False
        self.other_driver_on_fail = False
        self.corrupt_on_reset_fail = False
        self.pm_reset_restores = False
        self.pm_reset_fails = False
        self.rescan_restores = True
        self.rescan_size_index = None
        self.auto_bind_on_rescan = True
        self.saved_config = None
        self.root_removed = False
        self.card_num = 0
        self.render_num = 128
        self.card_name = None
        self.render_name = None
        self.gpu_bdf = None
        self.gpu_dir = None
        self.dev_node_paths = []
        self._make_root_port()
        self.make_gpu(bdf)

    def _write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def _make_root_port(self):
        os.makedirs(self.root_base, exist_ok=True)
        for name in ("reset_subordinate", "remove", "reset"):
            self._write(os.path.join(self.root_base, name), "0\n")
        self._write(os.path.join(self.root_base, "current_link_speed"),
                    "8.0 GT/s PCIe\n")
        self._write(os.path.join(self.root_base, "current_link_width"), "8\n")
        self._write(os.path.join(self.root_base, "max_link_speed"),
                    "8.0 GT/s PCIe\n")
        self._write(os.path.join(self.root_base, "max_link_width"), "8\n")
        cfg = bytearray(4096)
        # 0xc00000000 - 0xfffffffff prefetch window
        _put(cfg, 0x24, 0x0000, 2)
        _put(cfg, 0x26, 0xfff0, 2)
        _put(cfg, 0x28, 0x0000000c, 4)
        _put(cfg, 0x2c, 0x0000000f, 4)
        with open(os.path.join(self.root_base, "config"), "wb") as f:
            f.write(cfg)
        link = os.path.join(self.devs, self.root_bdf)
        if os.path.lexists(link):
            os.unlink(link)
        os.symlink(self.root_base, link)

    def _clear_drm(self):
        drm = os.path.join(self.sysroot, "class", "drm")
        if os.path.isdir(drm):
            for name in os.listdir(drm):
                p = os.path.join(drm, name)
                if os.path.islink(p) or os.path.isfile(p):
                    os.unlink(p)
                elif os.path.isdir(p):
                    shutil.rmtree(p)
        else:
            os.makedirs(drm)
        for p in self.dev_node_paths:
            try:
                os.unlink(p)
            except OSError:
                pass
        self.dev_node_paths = []
        for name in os.listdir(self.dev_dri):
            p = os.path.join(self.dev_dri, name)
            if os.path.islink(p) or os.path.isfile(p) or stat.S_ISCHR(
                    os.lstat(p).st_mode):
                os.unlink(p)

    def _remove_root_tree(self):
        self._clear_drm()
        for name in list(os.listdir(self.devs)):
            link = os.path.join(self.devs, name)
            if os.path.islink(link):
                os.unlink(link)
        shutil.rmtree(self.root_base, ignore_errors=True)
        with open(os.path.join(self.sysroot, "bus", "pci", "rescan"), "w") as f:
            pass
        self.gpu_dir = None

    def _make_dev_node(self, name, minor):
        path = os.path.join(self.dev_dri, name)
        if os.path.lexists(path):
            os.unlink(path)
        os.mknod(path, stat.S_IFCHR | 0o666, os.makedev(226, minor))
        self.dev_node_paths.append(path)

    def _default_config(self, size_index=14, cap_raw=0x7f000,
                        ctrl_extra=0):
        cfg = bytearray(4096)
        # PCI config identity: vendor 0x8086 low, device 0xe20b high.
        _put(cfg, 0x00, 0xe20b8086, 4)
        _put(cfg, 0x04, 0x0406, 2)
        # extended cap list: 0x100 -> next 0x420 -> ReBAR cap id 0x15
        _put(cfg, 0x100, 0x0001 | (1 << 16) | (0x420 << 20), 4)
        _put(cfg, 0x420, 0x15 | (1 << 16), 4)
        _put(cfg, 0x424, cap_raw, 4)
        ctrl = 0x22 | (size_index << 8) | ctrl_extra
        _put(cfg, 0x428, ctrl, 4)
        return cfg

    def make_gpu(self, bdf, readable=True, driver="xe", size_index=14,
                 cap_raw=0x7f000, ctrl_extra=0, config_bytes=None,
                 card_name=None, render_name=None, increment_minors=False):
        if increment_minors:
            self.card_num += 1
            self.render_num += 1
        os.makedirs(self.root_base, exist_ok=True)
        gpu_dir = os.path.join(
            self.root_base, "0000:10:00.0", "0000:11:01.0", bdf)
        os.makedirs(gpu_dir, exist_ok=True)
        self.gpu_bdf = bdf
        self.gpu_dir = gpu_dir
        if readable:
            self._write(os.path.join(gpu_dir, "vendor"), "0x8086\n")
            self._write(os.path.join(gpu_dir, "device"), "0xe20b\n")
            self._write(os.path.join(gpu_dir, "power_state"), "D0\n")
        else:
            for name in ("vendor", "device"):
                p = os.path.join(gpu_dir, name)
                if os.path.exists(p):
                    os.unlink(p)
            self._write(os.path.join(gpu_dir, "power_state"), "D3cold\n")
        self._write(os.path.join(gpu_dir, "reset_method"), "\n")
        self._write(os.path.join(gpu_dir, "current_link_speed"),
                    "2.5 GT/s PCIe\n")
        self._write(os.path.join(gpu_dir, "current_link_width"), "1\n")
        self._write(os.path.join(gpu_dir, "max_link_speed"), "2.5 GT/s PCIe\n")
        self._write(os.path.join(gpu_dir, "max_link_width"), "1\n")
        if size_index == 14:
            res = ("0x00000000c0000000 0x00000000c0ffffff 0x0000000000140204\n"
                   "0x0000000000000000 0x0000000000000000 0x0000000000000000\n"
                   "0x0000000c00000000 0x0000000fffffffff 0x000000000014220c\n")
        else:
            res = ("0x00000000c0000000 0x00000000c0ffffff 0x0000000000140204\n"
                   "0x0000000000000000 0x0000000000000000 0x0000000000000000\n"
                   "0x0000000084000000 0x0000000093ffffff 0x000000000014220c\n")
        self._write(os.path.join(gpu_dir, "resource"), res)
        if config_bytes is None:
            config_bytes = self._default_config(
                size_index=size_index, cap_raw=cap_raw,
                ctrl_extra=ctrl_extra)
        with open(os.path.join(gpu_dir, "config"), "wb") as f:
            f.write(config_bytes)
        driver_link = os.path.join(gpu_dir, "driver")
        if os.path.islink(driver_link):
            os.unlink(driver_link)
        if driver:
            os.symlink(self.drvdir, driver_link)
        link = os.path.join(self.devs, bdf)
        if os.path.lexists(link):
            os.unlink(link)
        os.symlink(gpu_dir, link)

        self._clear_drm()
        if card_name is None:
            card_name = f"card{self.card_num}"
        if render_name is None:
            render_name = f"renderD{self.render_num}"
        self.card_name = card_name
        self.render_name = render_name
        drm = os.path.join(self.sysroot, "class", "drm")
        for name, minor in ((card_name, self.card_num),
                            (render_name, self.render_num)):
            d = os.path.join(drm, name)
            os.makedirs(d, exist_ok=True)
            os.symlink(gpu_dir, os.path.join(d, "device"))
            self._write(os.path.join(d, "dev"), f"226:{minor}\n")
            self._make_dev_node(name, minor)

    def _read_config(self, gpu_dir=None):
        gpu_dir = gpu_dir or self.gpu_dir
        if not gpu_dir:
            return None
        try:
            with open(os.path.join(gpu_dir, "config"), "rb") as f:
                return f.read()
        except OSError:
            return None

    def _real_dev(self, bdf):
        link = os.path.join(self.devs, bdf)
        if not os.path.islink(link):
            return None
        try:
            return os.path.realpath(link)
        except OSError:
            return None

    def _restore_readable_gpu(self):
        if not self.gpu_bdf:
            return
        cfg = self._read_config()
        if cfg is not None:
            self.saved_config = bytes(cfg)
        cfg = self.saved_config or bytes(self._default_config())
        ctrl = _get(bytearray(cfg), 0x428, 4)
        size_index = (ctrl >> 8) & 0x1f
        # Keep the same DRM names when PM reset restores an existing slot.
        self.make_gpu(self.gpu_bdf, readable=True, driver="xe",
                      size_index=size_index, config_bytes=bytearray(cfg),
                      card_name=self.card_name,
                      render_name=self.render_name)

    def fake_write(self, path, value):
        real = os.path.realpath(path)
        self.events.append((real, value.strip()))
        path = real
        root = self.root_base
        if path == os.path.join(root, "reset_subordinate"):
            if self.fail_reset:
                if self.other_driver_on_fail:
                    other = os.path.join(self.sysroot, "bus", "pci",
                                         "drivers", "other")
                    os.makedirs(other, exist_ok=True)
                    if self.gpu_dir:
                        link = os.path.join(self.gpu_dir, "driver")
                        if os.path.lexists(link):
                            os.unlink(link)
                        os.symlink(other, link)
                if self.corrupt_on_reset_fail and self.gpu_dir:
                    link = os.path.join(self.gpu_dir, "driver")
                    if os.path.lexists(link):
                        os.unlink(link)
                    for name in ("vendor", "device"):
                        p = os.path.join(self.gpu_dir, name)
                        if os.path.exists(p):
                            os.unlink(p)
                    self._write(os.path.join(self.gpu_dir, "power_state"),
                                "D3cold\n")
                raise OSError(errno.EROFS, "Read-only file system", path)
            self.orig_write(path, value)
            return
        if path == os.path.join(root, "reset"):
            if self.pm_reset_fails:
                raise OSError(errno.EIO, "PM reset failed", path)
            self.orig_write(path, value)
            if self.pm_reset_restores:
                self._restore_readable_gpu()
            return
        if path == os.path.join(root, "remove"):
            if self.gpu_dir:
                cfg = self._read_config()
                if cfg is not None:
                    self.saved_config = cfg
            self.orig_write(path, value)
            self._remove_root_tree()
            self.root_removed = True
            return
        if path == self.rescan:
            self.orig_write(path, value)
            if self.root_removed or not os.path.isdir(root):
                self._make_root_port()
                if self.rescan_restores:
                    cfg = bytearray(
                        self.saved_config or bytes(self._default_config()))
                    ctrl = _get(cfg, 0x428, 4)
                    if self.rescan_size_index is not None:
                        size_index = self.rescan_size_index
                        new_ctrl = ((ctrl & ~0x1f00) |
                                    (size_index << 8))
                        _put(cfg, 0x428, new_ctrl, 4)
                    else:
                        size_index = (ctrl >> 8) & 0x1f
                    bdf = self.next_bdf or self.gpu_bdf
                    self.gpu_bdf = bdf
                    self.make_gpu(
                        bdf, readable=True,
                        driver="xe" if self.auto_bind_on_rescan else None,
                        size_index=size_index, config_bytes=bytearray(cfg),
                        increment_minors=True)
                self.root_removed = False
            return
        if path == os.path.join(self.drvdir, "unbind"):
            self.orig_write(path, value)
            dev = self._real_dev(value.strip())
            link = os.path.join(dev, "driver") if dev else None
            if link and os.path.islink(link):
                os.unlink(link)
            return
        if path == os.path.join(self.drvdir, "bind"):
            self.orig_write(path, value)
            dev = self._real_dev(value.strip())
            if dev:
                link = os.path.join(dev, "driver")
                if not os.path.islink(link):
                    os.symlink(self.drvdir, link)
            return
        self.orig_write(path, value)

    def event_names(self):
        out = []
        for path, value in self.events:
            if path.startswith(self.root_base):
                out.append(("root:" + os.path.basename(path), value))
            else:
                out.append((os.path.basename(path), value))
        return out


class GpuRecoveryTest(unittest.TestCase):
    SETTINGS = (
        "SYSFS", "DEV_DRI_DIR", "GPU_BDF", "GPU_ROOT_PORT",
        "GPU_RESET_SETTLE", "GPU_RESET_COOLDOWN", "GPU_RESET_TIMEOUT",
        "GPU_PM_RESET_SETTLE", "GPU_REMOVE_SETTLE", "GPU_RESCAN_SETTLE",
        "GPU_RESCAN_TIMEOUT", "GPU_BIND_TIMEOUT", "GPU_DRM_TIMEOUT",
        "GPU_VERIFY_TIMEOUT", "GPU_MAX_FAILURES", "GPU_STATE_DIR",
        "GPU_STATE_FILE", "_GPU_STUCK", "_GPU_STUCK_SINCE",
        "_GPU_RESET_STARTED", "_GPU_ACTIVE_STEP", "_GPU_STEPS", "_GPU_MODE",
        "_GPU_STATE", "_GPU_CANCEL", "_GPU_ACTIVE_BDF", "_sysfs_writable",
    )

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gpu-recovery-test-")
        self.fx = GpuFixture(self.tmp)
        self._orig = {name: getattr(server, name) for name in self.SETTINGS}
        server.SYSFS = self.fx.sysroot
        server.DEV_DRI_DIR = self.fx.dev_dri
        server.GPU_BDF = ""
        server.GPU_ROOT_PORT = "0000:00:03.1"
        server.GPU_RESET_SETTLE = 0.01
        server.GPU_RESET_COOLDOWN = 60
        server.GPU_RESET_TIMEOUT = 5
        server.GPU_PM_RESET_SETTLE = 0.01
        server.GPU_REMOVE_SETTLE = 0.01
        server.GPU_RESCAN_SETTLE = 0.0
        server.GPU_RESCAN_TIMEOUT = 0.5
        server.GPU_BIND_TIMEOUT = 0.5
        server.GPU_DRM_TIMEOUT = 0.5
        server.GPU_VERIFY_TIMEOUT = 0.5
        server.GPU_MAX_FAILURES = 3
        server.GPU_STATE_DIR = self.fx.state_dir
        server.GPU_STATE_FILE = self.fx.state_file
        server._GPU_STUCK = False
        server._GPU_STUCK_SINCE = None
        server._GPU_RESET_STARTED = None
        server._GPU_ACTIVE_STEP = None
        server._GPU_STEPS = None
        server._GPU_MODE = None
        server._GPU_STATE = None
        server._GPU_CANCEL = threading.Event()
        server._GPU_ACTIVE_BDF = None
        server.AUDIT.clear()
        self._orig_write_sysfs = server._write_sysfs
        server._write_sysfs = self.fx.fake_write
        self.servers = []

    def tearDown(self):
        for httpd in self.servers:
            httpd.shutdown()
            httpd.server_close()
        server._write_sysfs = self._orig_write_sysfs
        for name, val in self._orig.items():
            setattr(server, name, val)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def serve(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.servers.append(httpd)
        return httpd.server_address[1]

    def request(self, port, method, path, body=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", data=body, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    # --- status / discovery ------------------------------------------------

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

    def test_status_dynamic_discovery_and_rich_fields(self):
        port = self.serve()
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertEqual(code, 200)
        self.assertEqual(st["bdf"], "0000:12:00.0")
        self.assertIsNone(st["configured_bdf"])
        self.assertTrue(st["present"])
        self.assertTrue(st["bound"])
        self.assertEqual(st["driver"], "xe")
        self.assertTrue(st["config_readable"])
        self.assertTrue(st["config_writable"])
        self.assertTrue(st["rebar_writable"])
        self.assertTrue(st["state_writable"])
        self.assertEqual(st["bar2_size_bytes"], 16 * 1024 ** 3)
        self.assertEqual(st["bar2_size_human"], "16GiB")
        self.assertTrue(st["bar2_ok"])
        self.assertEqual(st["rebar_cap_offset"], "0x424")
        self.assertEqual(st["rebar_ctrl_offset"], "0x428")
        self.assertEqual(st["rebar_ctrl"], "0x00000e22")
        self.assertEqual(st["rebar_size_index"], 14)
        self.assertEqual(st["rebar_supported_mask"], "0x7f00")
        self.assertTrue(st["rebar_supported_16g"])
        self.assertEqual(st["drm_sysfs_cards"], ["card0"])
        self.assertEqual(st["drm_sysfs_renders"], ["renderD128"])
        self.assertTrue(st["drm_dev_nodes"]["renderD128"]["char_device"])
        self.assertEqual(st["health"], "healthy")
        self.assertEqual(st["issues"], [])
        self.assertEqual(st["root_port_prefetch_window"],
                         {"start": "0xc00000000", "end": "0xfffffffff"})
        self.assertEqual(st["root_port_link_speed"], "8.0 GT/s PCIe")
        self.assertEqual(st["discovered_by"], "pci_id_under_root_port")
        self.assertEqual(st["endpoint_link_speed"], "2.5 GT/s PCIe")
        self.assertEqual(st["endpoint_link_width"], "1")
        self.assertFalse(st["blocked"])
        self.assertTrue(all(st["sysfs_writable"].values()))
        self.assertIn("0000:12:00.0", [c["bdf"] for c in st["root_port_children"]])

    def test_discovery_detects_same_id_outside_root_port_and_refuses(self):
        # Stale old tree with the old BDF outside the dedicated root port.
        # Discovery still finds the real card but recovery fails closed.
        old_dir = os.path.join(
            self.fx.sysroot, "devices", "pci0000:00", "0000:08:00.0",
            "0000:09:01.0", "0000:0a:00.0")
        os.makedirs(old_dir, exist_ok=True)
        for name, val in (("vendor", "0x8086\n"), ("device", "0xe20b\n")):
            with open(os.path.join(old_dir, name), "w") as f:
                f.write(val)
        os.symlink(old_dir, os.path.join(self.fx.devs, "0000:0a:00.0"))
        port = self.serve()
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertEqual(code, 200)
        self.assertEqual(st["bdf"], "0000:12:00.0")
        self.assertEqual(len(st["root_port_children"]), 1)
        self.assertEqual([m["bdf"] for m in
                          st["outside_root_port_matches"]], ["0000:0a:00.0"])
        self.assertIn("gpu_outside_root_port", st["issues"])
        self.assertEqual(st["health"], "degraded")
        events_before = list(self.fx.events)
        for path in ("/gpu/reset", "/gpu/recover"):
            code, body = self.request(port, "POST", path)
            self.assertEqual(code, 412, (path, body))
            self.assertEqual(body["code"], "identity_mismatch")
        self.assertEqual(self.fx.events, events_before)

    def test_pin_mismatch_refuses_without_writes(self):
        server.GPU_BDF = "0000:0a:00.0"
        port = self.serve()
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertEqual(code, 200)
        self.assertTrue(st["pin_mismatch"])
        self.assertIn("configured_bdf_mismatch", st["warnings"])
        self.assertNotIn("configured_bdf_mismatch", st["issues"])
        events_before = list(self.fx.events)
        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 412)
        self.assertEqual(body["code"], "identity_mismatch")
        self.assertEqual(self.fx.events, events_before)

    # --- preflight / quick reset ------------------------------------------

    def test_readonly_sysfs_is_refused_before_unbind(self):
        reset_path = os.path.realpath(
            os.path.join(self.fx.root_base, "reset_subordinate"))
        orig_probe = server._sysfs_writable

        def probe(path):
            if os.path.realpath(path) == reset_path:
                return False, OSError(errno.EROFS, "Read-only file system",
                                      path)
            return orig_probe(path)

        server._sysfs_writable = probe
        events_before = list(self.fx.events)
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 412)
        self.assertEqual(body["code"], "config_error")
        self.assertIn("not writable", body["error"])
        self.assertEqual(self.fx.events, events_before)
        self.assertTrue(os.path.islink(
            os.path.join(self.fx.gpu_dir, "driver")))

        code, st = self.request(port, "GET", "/gpu/status")
        self.assertEqual(code, 200)
        self.assertFalse(st["sysfs_writable"]["reset_subordinate"])
        self.assertTrue(st["bound"])
        self.assertFalse(st["blocked"])

    def test_sibling_driver_refuses_before_writes(self):
        audio = os.path.join(
            self.fx.root_base, "0000:10:00.0", "0000:11:02.0",
            "0000:13:00.0")
        os.makedirs(audio, exist_ok=True)
        for name, val in (("vendor", "0x8086\n"), ("device", "0xe2f7\n")):
            with open(os.path.join(audio, name), "w") as f:
                f.write(val)
        os.symlink(audio, os.path.join(self.fx.devs, "0000:13:00.0"))
        hda = os.path.join(self.fx.sysroot, "bus", "pci", "drivers",
                           "snd_hda_intel")
        os.makedirs(hda, exist_ok=True)
        os.symlink(hda, os.path.join(audio, "driver"))
        port = self.serve()
        for path in ("/gpu/reset", "/gpu/recover"):
            code, body = self.request(port, "POST", path)
            self.assertEqual(code, 412, (path, body))
            self.assertEqual(body["code"], "sibling_driver")
        self.assertEqual(self.fx.events, [])

    def test_quick_reset_refuses_small_bar_without_writes(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8)
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 412)
        self.assertEqual(body["code"], "small_bar")
        self.assertEqual(self.fx.events, [])
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertFalse(st["bar2_ok"])
        self.assertIn("small_bar2:256MiB", st["issues"])

    def test_quick_reset_succeeds_dynamic(self):
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["mode"], "quick")
        self.assertEqual(body["tier"], "quick_reset")
        self.assertEqual(body["device"], "0000:12:00.0")
        names = [s["step"] for s in body["steps"]]
        self.assertEqual(names, [
            "unbind", "wait_unbind", "reset_subordinate", "settle",
            "bind", "wait_bind", "wait_drm", "verify"])
        self.assertEqual(self.fx.event_names(), [
            ("unbind", "0000:12:00.0"),
            ("root:reset_subordinate", "1"),
            ("bind", "0000:12:00.0"),
        ])
        self.assertTrue(os.path.islink(
            os.path.join(self.fx.gpu_dir, "driver")))
        self.assertTrue(body["status"]["healthy"] if "healthy" in body["status"]
                        else body["status"]["health"] == "healthy")
        code, audit = self.request(port, "GET", "/audit")
        self.assertEqual(code, 200)
        self.assertTrue(any(a["action"] == "gpu_reset" and a["ok"]
                            and a.get("mode") == "quick" for a in audit))
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertEqual(st["last_action"], "quick_ok:quick_reset")
        self.assertEqual(st["consecutive_failures"], 0)

    def test_failed_reset_does_not_rebind_after_attempt(self):
        # A failed/ETIME reset_subordinate write may have left the device
        # mid-reset; binding xe onto it blindly is unsafe.
        self.fx.fail_reset = True
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 500)
        self.assertEqual(body["code"], "reset_failed")
        names = [s["step"] for s in body["steps"]]
        self.assertEqual(names, ["unbind", "wait_unbind",
                                 "reset_subordinate"])
        self.assertFalse(os.path.islink(
            os.path.join(self.fx.gpu_dir, "driver")))
        self.assertEqual(self.fx.event_names(), [
            ("unbind", "0000:12:00.0"),
            ("root:reset_subordinate", "1"),
        ])
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertEqual(st["consecutive_failures"], 1)
        self.assertFalse(st["blocked"])
        self.assertEqual(st["last_action"], "quick_failed")

    def test_failed_reset_with_other_driver_does_not_bind(self):
        self.fx.fail_reset = True
        self.fx.other_driver_on_fail = True
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 500)
        names = [s["step"] for s in body["steps"]]
        self.assertEqual(names, ["unbind", "wait_unbind",
                                 "reset_subordinate"])
        self.assertFalse(any(name == "bind" for name, _ in
                             self.fx.event_names()))

    def test_rollback_bind_reports_already_bound_and_other_driver(self):
        # The helper itself: bound to xe is a no-op success; a foreign
        # driver link is reported and never overwritten.
        steps = []
        server._rollback_bind(self.fx.gpu_dir, self.fx.drvdir, steps)
        self.assertTrue(steps[-1]["ok"])
        self.assertEqual(steps[-1]["detail"], "already bound to xe")
        link = os.path.join(self.fx.gpu_dir, "driver")
        os.unlink(link)
        other = os.path.join(self.fx.sysroot, "bus", "pci", "drivers",
                             "other")
        os.makedirs(other, exist_ok=True)
        os.symlink(other, link)
        steps = []
        server._rollback_bind(self.fx.gpu_dir, self.fx.drvdir, steps)
        self.assertFalse(steps[-1]["ok"])
        self.assertIn("other, not xe", steps[-1]["error"])
        self.assertEqual(os.path.realpath(link), os.path.realpath(other))

    def test_failure_after_bus_reset_does_not_rollback(self):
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
        self.assertFalse(os.path.islink(
            os.path.join(self.fx.gpu_dir, "driver")))

    def test_stuck_timeout_does_not_rollback_and_latches(self):
        started = threading.Event()
        done = threading.Event()
        reset_path = os.path.join(self.fx.root_base, "reset_subordinate")
        orig_fake = self.fx.fake_write

        def fake(path, value):
            real = os.path.realpath(path)
            self.fx.events.append((real, value.strip()))
            if real == reset_path:
                started.set()
                while not server._GPU_STUCK:
                    threading.Event().wait(0.01)
                done.set()
                raise OSError(errno.EIO, "late failure", path)
            return orig_fake(path, value)

        server._write_sysfs = fake
        server.GPU_RESET_TIMEOUT = 0.1
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 504)
        self.assertEqual(body["code"], "stuck")
        self.assertTrue(started.wait(2))
        self.assertTrue(done.wait(2))
        threading.Event().wait(0.2)
        self.assertFalse(any(name == "bind" for name, _ in
                             self.fx.event_names()))
        self.assertFalse(os.path.islink(
            os.path.join(self.fx.gpu_dir, "driver")))
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertTrue(st["reset_stuck"])
        self.assertTrue(st["blocked"])
        self.assertEqual(st["blocked_reason"], "reset_stuck")
        # In-process stuck latches 504 until unblock / host power cycle.
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 504)
        self.assertEqual(body["code"], "stuck")

    def test_persistent_state_cooldown_survives_restart(self):
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 200, body)
        with open(self.fx.state_file) as f:
            state = json.load(f)
        self.assertEqual(state["fail_count"], 0)
        self.assertIn("quick_ok", state["last_action"])
        # Simulate a sidecar restart: memory cleared, state file remains.
        server._GPU_STATE = None
        server._GPU_STUCK = False
        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 429)
        self.assertEqual(body["code"], "cooldown")
        self.assertGreater(body["retry_after"], 0)
        # Simulate host reboot: boot_id mismatch clears cooldown/failure state.
        state["boot_id"] = "old-boot-id"
        with open(self.fx.state_file, "w") as f:
            json.dump(state, f)
        server._GPU_STATE = None
        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 200, body)

    def test_repeated_failures_latch_blocked_and_unblock(self):
        server.GPU_RESET_COOLDOWN = 0
        server.GPU_MAX_FAILURES = 2
        self.fx.fail_reset = True
        port = self.serve()
        for expected in (1, 2):
            code, body = self.request(port, "POST", "/gpu/reset")
            self.assertEqual(code, 500)
            code, st = self.request(port, "GET", "/gpu/status")
            self.assertEqual(st["consecutive_failures"], expected)
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertTrue(st["blocked"])
        self.assertEqual(st["blocked_reason"], "2 consecutive failures")
        # Restart persistence and blocked response.
        server._GPU_STATE = None
        events_before = list(self.fx.events)
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 503)
        self.assertEqual(body["code"], "manual_required")
        self.assertEqual(self.fx.events, events_before)
        code, body = self.request(port, "POST", "/gpu/unblock")
        self.assertEqual(code, 200, body)
        self.assertFalse(body["blocked"])
        self.assertFalse(body["status"]["blocked"])
        self.assertEqual(body["status"]["consecutive_failures"], 0)

    def test_body_rejected_on_all_gpu_actions(self):
        port = self.serve()
        for path in ("/gpu/reset", "/gpu/recover", "/gpu/unblock"):
            code, body = self.request(port, "POST", path, body=b"{}")
            self.assertEqual(code, 400, (path, body))
            self.assertIn("takes no body", body["error"])
        self.assertEqual(self.fx.events, [])

    # --- full recover ------------------------------------------------------

    def test_recover_small_bar_restores_16g_rebar_and_reenumerates(self):
        # Preserve an unrelated high control bit and check exact target ctrl.
        self.fx.make_gpu("0000:12:00.0", size_index=8,
                         ctrl_extra=0x00010000)
        self.fx.saved_config = None
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["mode"], "recover")
        self.assertEqual(body["tier"], "rebar_reenumerate")
        self.assertEqual(body["device"], "0000:14:00.0")
        self.assertEqual(body["bdf"], "0000:14:00.0")
        steps = body["steps"]
        names = [s["step"] for s in steps]
        self.assertIn("restore_rebar", names)
        self.assertIn("remove_root_port", names)
        self.assertIn("rescan", names)
        self.assertIn("wait_reenumerate", names)
        self.assertIn("verify_after_rescan", names)
        rebar_step = next(s for s in steps if s["step"] == "restore_rebar")
        self.assertTrue(rebar_step["ok"])
        self.assertTrue(rebar_step["detail"]["changed"])
        self.assertEqual(rebar_step["detail"]["ctrl_before"], "0x00010822")
        self.assertEqual(rebar_step["detail"]["ctrl_after"], "0x00010e22")
        # Read config from the new BDF tree: target preserved and ctrl written.
        new_cfg = self.fx._read_config()
        self.assertEqual(_get(new_cfg, 0x428, 4), 0x00010e22)
        self.assertEqual(_get(new_cfg, 0x04, 2) & 0x0002, 0)
        self.assertEqual(self.fx.gpu_bdf, "0000:14:00.0")
        self.assertTrue(os.path.islink(
            os.path.join(self.fx.gpu_dir, "driver")))
        self.assertTrue(body["status"]["bar2_ok"])
        self.assertEqual(body["status"]["rebar_ctrl"], "0x00010e22")
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertEqual(st["bdf"], "0000:14:00.0")
        self.assertEqual(st["health"], "healthy")
        self.assertEqual(st["last_action"], "recover_ok:rebar_reenumerate")

    def test_recover_d3cold_pm_reset_path(self):
        self.fx.make_gpu("0000:12:00.0", readable=False, driver="xe")
        self.fx.pm_reset_restores = True
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 200, body)
        self.assertEqual(body["tier"], "power_recovery")
        names = [s["step"] for s in body["steps"]]
        self.assertIn("root_port_pm_reset", names)
        self.assertNotIn("remove_root_port", names)
        self.assertIn(("unbind", "0000:12:00.0"), self.fx.event_names())
        self.assertTrue(any(n == "root:reset" for n, _ in
                            self.fx.event_names()))
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertEqual(st["health"], "healthy")
        self.assertEqual(st["bdf"], "0000:12:00.0")

    def test_recover_d3cold_with_sysfs_identity_uses_power_tier(self):
        # Regression: sysfs vendor/device can remain readable while config
        # space is unreadable and the card sits in D3cold. Recover must still
        # enter the power tier, not fail trying to write ReBAR first.
        self.fx.make_gpu("0000:12:00.0", size_index=14, driver="xe")
        self.fx._write(os.path.join(self.fx.gpu_dir, "power_state"),
                       "D3cold\n")
        with open(os.path.join(self.fx.gpu_dir, "config"), "wb") as f:
            f.write(b"")
        self.fx.pm_reset_restores = True
        port = self.serve()
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertEqual(code, 200)
        self.assertTrue(st["present"])
        self.assertFalse(st["config_readable"])
        self.assertIn("config_unreadable", st["issues"])
        self.assertIn("power_D3cold", st["issues"])
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 200, body)
        self.assertEqual(body["tier"], "power_recovery")
        names = [s["step"] for s in body["steps"]]
        self.assertIn("root_port_pm_reset", names)
        self.assertNotIn("restore_rebar", names)
        self.assertTrue(any(n == "root:reset" for n, _ in
                            self.fx.event_names()))
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertTrue(st["config_readable"])
        self.assertEqual(st["health"], "healthy")

    def test_recover_unreadable_remove_rescan_path(self):
        self.fx.make_gpu("0000:12:00.0", readable=False, driver=None)
        self.fx.pm_reset_restores = False
        self.fx.rescan_restores = True
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 200, body)
        self.assertEqual(body["tier"], "power_recovery")
        names = [s["step"] for s in body["steps"]]
        self.assertIn("root_port_pm_reset", names)
        self.assertIn("remove_root_port_power", names)
        self.assertIn("rescan_after_power", names)
        self.assertEqual(body["bdf"], "0000:14:00.0")
        self.assertEqual(body["status"]["health"], "healthy")

    def test_recover_manual_required_persists_block_then_unblock(self):
        self.fx.make_gpu("0000:12:00.0", readable=False, driver=None)
        self.fx.pm_reset_restores = False
        self.fx.rescan_restores = False
        server.GPU_RESCAN_TIMEOUT = 0.25
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 503, body)
        self.assertEqual(body["code"], "manual_required")
        self.assertEqual(body["reason"], "gpu_unreadable")
        self.assertTrue(any(s["step"] == "wait_reenumerate_power"
                            and not s["ok"] for s in body["steps"]))
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertTrue(st["blocked"])
        self.assertEqual(st["blocked_reason"], "gpu_unreadable")
        self.assertFalse(st["present"])
        # Restart: blocked persists; another recover does no hardware writes.
        server._GPU_STATE = None
        events_before = list(self.fx.events)
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 503)
        self.assertEqual(body["code"], "manual_required")
        self.assertEqual(self.fx.events, events_before)
        code, body = self.request(port, "POST", "/gpu/unblock")
        self.assertEqual(code, 200, body)
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertFalse(st["blocked"])

    def test_recover_rejects_unsupported_16g_before_unbind(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8,
                         cap_raw=0x3f000)
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 412, body)
        self.assertEqual(body["code"], "config_error")
        self.assertEqual(self.fx.events, [])
        self.assertTrue(os.path.islink(
            os.path.join(self.fx.gpu_dir, "driver")))
        cfg = self.fx._read_config()
        self.assertEqual(_get(cfg, 0x428, 4), 0x00000822)
        self.assertEqual(_get(cfg, 0x04, 2), 0x0406)
        self.assertFalse(any(n.startswith("root:remove") for n, _ in
                             self.fx.event_names()))

    def test_recover_bind_existing_unbound_16g(self):
        self.fx.make_gpu("0000:12:00.0", size_index=14, driver=None)
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 200, body)
        self.assertEqual(body["tier"], "bind_existing")
        self.assertEqual(self.fx.event_names(), [
            ("bind", "0000:12:00.0"),
        ])

    def test_recover_quick_tier_then_escalates_on_failed_reset(self):
        self.fx.fail_reset = True
        self.fx.next_bdf = "0000:16:00.0"
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 200, body)
        self.assertEqual(body["tier"], "rebar_reenumerate")
        self.assertEqual(body["device"], "0000:16:00.0")
        names = [s["step"] for s in body["steps"]]
        self.assertIn("reset_subordinate", names)
        self.assertTrue(any(s["step"] == "reset_subordinate" and not s["ok"]
                            for s in body["steps"]))
        self.assertIn("restore_rebar", names)
        self.assertIn("remove_root_port", names)
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertEqual(st["health"], "healthy")
        self.assertEqual(st["bdf"], "0000:16:00.0")

    def test_missing_container_dev_node_is_warning_not_health_failure(self):
        os.unlink(os.path.join(self.fx.dev_dri, "renderD128"))
        port = self.serve()
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertEqual(code, 200)
        self.assertEqual(st["health"], "healthy")
        self.assertEqual(st["issues"], [])
        self.assertIn("missing_dev_node", " ".join(st["warnings"]))
        self.assertFalse(st["drm_dev_nodes"]["renderD128"]["char_device"])
        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 200, body)

    def test_quick_reset_refuses_unreadable_config_before_writes(self):
        with open(os.path.join(self.fx.gpu_dir, "config"), "wb") as f:
            f.write(b"")
        port = self.serve()
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertEqual(code, 200)
        self.assertFalse(st["config_readable"])
        self.assertFalse(st["identity_match"])
        self.assertIn("config_unreadable", st["issues"])
        events_before = list(self.fx.events)
        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 412, body)
        self.assertEqual(body["code"], "config_error")
        self.assertEqual(self.fx.events, events_before)

    def test_timeout_during_settle_cancels_remaining_steps(self):
        real_sleep = server.time.sleep
        settle_entered = threading.Event()

        def fake_sleep(sec):
            if abs(sec - 7.77) < 0.001:
                settle_entered.set()
                while not server._GPU_STUCK:
                    real_sleep(0.01)
                return
            real_sleep(min(sec, 0.01))

        server.GPU_RESET_SETTLE = 7.77
        server.GPU_RESET_TIMEOUT = 0.1
        with mock.patch.object(server.time, "sleep", side_effect=fake_sleep):
            port = self.serve()
            code, body = self.request(port, "POST", "/gpu/reset")
            self.assertEqual(code, 504, body)
            self.assertEqual(body["code"], "stuck")
            self.assertTrue(settle_entered.wait(2))
            end = threading.Event()
            end.wait(0.2)
        names = [name for name, _ in self.fx.event_names()]
        self.assertIn("root:reset_subordinate", names)
        self.assertNotIn("bind", names)
        self.assertFalse(os.path.islink(
            os.path.join(self.fx.gpu_dir, "driver")))
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertTrue(st["reset_stuck"])
        self.assertTrue(st["blocked"])

    def test_recover_rescan_small_bar_requires_manual_and_blocks(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8)
        self.fx.rescan_size_index = 8
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 503, body)
        self.assertEqual(body["code"], "manual_required")
        self.assertEqual(body["reason"], "rebar_not_restored")
        self.assertIn("remove_root_port", [s["step"] for s in body["steps"]])
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertTrue(st["blocked"])
        self.assertEqual(st["blocked_reason"], "rebar_not_restored")
        events_before = list(self.fx.events)
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 503)
        self.assertEqual(self.fx.events, events_before)

    def test_matching_pin_allows_successful_bdf_move(self):
        server.GPU_BDF = "0000:12:00.0"
        self.fx.make_gpu("0000:12:00.0", size_index=8)
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 200, body)
        self.assertEqual(body["bdf"], "0000:14:00.0")
        self.assertEqual(body["status"]["health"], "healthy")
        self.assertTrue(body["status"]["pin_mismatch"])
        self.assertIn("configured_bdf_mismatch", body["status"]["warnings"])

    def test_bind_existing_failure_then_power_recovery_success(self):
        self.fx.make_gpu("0000:12:00.0", size_index=14, driver=None)
        self.fx.pm_reset_restores = True

        def fail_and_break(*args, **kwargs):
            self.fx._write(os.path.join(self.fx.gpu_dir, "power_state"),
                           "D3cold\n")
            with open(os.path.join(self.fx.gpu_dir, "config"), "wb") as f:
                f.write(b"")
            raise OSError(errno.EIO, "bind failed")

        port = self.serve()
        with mock.patch.object(server, "_bind_with_retry",
                               side_effect=fail_and_break):
            code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 200, body)
        self.assertEqual(body["tier"], "power_recovery")
        names = [s["step"] for s in body["steps"]]
        self.assertIn("root_port_pm_reset", names)
        self.assertNotIn("remove_root_port", names)

    def test_recover_root_port_missing_rescan_recovers(self):
        self.fx._remove_root_tree()
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 200, body)
        self.assertEqual(body["tier"], "power_recovery")
        self.assertEqual(body["bdf"], "0000:14:00.0")
        names = [s["step"] for s in body["steps"]]
        self.assertIn("rescan_root_bus", names)
        self.assertIn("wait_root_port", names)

    def test_unbind_all_below_root_refuses_unexpected_sibling(self):
        audio = os.path.join(
            self.fx.root_base, "0000:10:00.0", "0000:11:02.0",
            "0000:13:00.0")
        os.makedirs(audio, exist_ok=True)
        for name, val in (("vendor", "0x8086\n"), ("device", "0xe2f7\n")):
            with open(os.path.join(audio, name), "w") as f:
                f.write(val)
        os.symlink(audio, os.path.join(self.fx.devs, "0000:13:00.0"))
        hda = os.path.join(self.fx.sysroot, "bus/pci/drivers",
                           "snd_hda_intel")
        os.makedirs(hda, exist_ok=True)
        os.symlink(hda, os.path.join(audio, "driver"))
        disc = server._discover_gpu()
        steps = []
        with self.assertRaises(server.GpuRefused) as cm:
            server._unbind_all_below_root(
                disc, steps, lambda name, fn: fn())
        self.assertEqual(cm.exception.code, "sibling_driver")
        self.assertEqual(self.fx.events, [])

    def test_rebar_readback_failure_restores_ctrl_and_command(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8)
        devdir = self.fx.gpu_dir
        orig_write = server._pci_write
        orig_read_dword = server._pci_read_dword
        wrote_ctrl = {"value": False}

        def write_wrap(dev, off, data):
            orig_write(dev, off, data)
            if off == 0x428:
                wrote_ctrl["value"] = True

        def read_wrap(dev, off):
            if off == 0x428 and wrote_ctrl["value"]:
                return 0xDEADBEEF
            return orig_read_dword(dev, off)

        with mock.patch.object(server, "_pci_write", side_effect=write_wrap), \
                mock.patch.object(server, "_pci_read_dword",
                                  side_effect=read_wrap):
            with self.assertRaises(server.GpuError):
                server._restore_rebar_16g(devdir)
        cfg = self.fx._read_config()
        self.assertEqual(_get(cfg, 0x428, 4), 0x00000822)
        self.assertEqual(_get(cfg, 0x04, 2), 0x0406)

    def test_remove_failure_rolls_back_rebar_ctrl_and_command(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8)
        remove_path = os.path.realpath(
            os.path.join(self.fx.root_base, "remove"))
        orig_fake = self.fx.fake_write

        def fake(path, value):
            real = os.path.realpath(path)
            if real == remove_path:
                self.fx.events.append((real, value.strip()))
                raise OSError(errno.EIO, "remove failed")
            return orig_fake(path, value)

        server._write_sysfs = fake
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 500, body)
        self.assertEqual(body["code"], "reset_failed")
        cfg = self.fx._read_config()
        self.assertEqual(_get(cfg, 0x428, 4), 0x00000822)
        self.assertEqual(_get(cfg, 0x04, 2), 0x0406)
        self.assertFalse(os.path.islink(
            os.path.join(self.fx.gpu_dir, "driver")))

    def test_unblock_busy_while_worker_lock_held(self):
        port = self.serve()
        self.assertTrue(server.GPU_LOCK.acquire(blocking=False))
        try:
            code, body = self.request(port, "POST", "/gpu/unblock")
        finally:
            server.GPU_LOCK.release()
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "busy")

    def test_malformed_and_whitespace_gpu_bodies_rejected(self):
        port = self.serve()

        def raw_post(extra_headers, body=b""):
            payload = (b"POST /gpu/reset HTTP/1.1\r\n"
                       b"Host: 127.0.0.1\r\n" + extra_headers + b"\r\n" + body)
            with socket.create_connection(("127.0.0.1", port),
                                          timeout=5) as sock:
                sock.sendall(payload)
                data = b""
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            return int(data.split(b" ", 2)[1])

        self.assertEqual(raw_post(b"Content-Length: -1\r\n"), 400)
        self.assertEqual(raw_post(b"Content-Length: nope\r\n"), 400)
        self.assertEqual(raw_post(b"Content-Length: +5\r\n"), 400)
        self.assertEqual(raw_post(b"Content-Length: 1_0\r\n"), 400)
        self.assertEqual(raw_post(
            b"Content-Length: 0\r\nContent-Length: 5\r\n"), 400)
        self.assertEqual(raw_post(
            b"Content-Length: 0, 2\r\n"), 400)
        self.assertEqual(
            raw_post(b"Transfer-Encoding: chunked\r\n"), 400)
        self.assertEqual(raw_post(b"Content-Length: 2048\r\n"), 413)
        # Positive Content-Length with fewer bytes than promised.
        payload = (b"POST /gpu/reset HTTP/1.1\r\n"
                   b"Host: 127.0.0.1\r\n"
                   b"Content-Length: 10\r\n\r\n   ")
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(payload)
            s.shutdown(socket.SHUT_WR)
            data = b""
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
        self.assertEqual(int(data.split(b" ", 2)[1]), 400)
        code, body = self.request(port, "POST", "/gpu/reset", body=b"   ")
        self.assertEqual(code, 400, body)
        self.assertEqual(self.fx.events, [])

    def test_state_write_failure_does_not_publish_cache(self):
        def mut(st):
            st["blocked"] = True
            st["blocked_reason"] = "not persisted"

        with mock.patch.object(server, "_write_gpu_state_locked",
                               side_effect=OSError(errno.EIO, "disk full")):
            with self.assertRaises(OSError):
                server._mutate_gpu_state(mut)
        self.assertIsNotNone(server._GPU_STATE)
        self.assertFalse(server._GPU_STATE["blocked"])
        self.assertEqual(server._GPU_STATE["blocked_reason"], "")

    def test_recover_rebar_already_16g_still_clears_memory_decode(self):
        # BAR2 is already 16GiB (size index 14), but Memory Space Enable must
        # still be cleared before root-port removal, and restoring must be
        # possible on remove failure.
        detail = server._restore_rebar_16g(self.fx.gpu_dir)
        self.assertTrue(detail["changed"])
        self.assertFalse(detail["ctrl_changed"])
        self.assertEqual(detail["command_before"], "0x0406")
        self.assertEqual(detail["command_after"], "0x0404")
        cfg = self.fx._read_config()
        self.assertEqual(_get(cfg, 0x04, 2), 0x0404)
        self.assertEqual(_get(cfg, 0x428, 4), 0x00000E22)
        server._rollback_rebar_write(self.fx.gpu_dir, detail)
        cfg = self.fx._read_config()
        self.assertEqual(_get(cfg, 0x04, 2), 0x0406)
        self.assertEqual(_get(cfg, 0x428, 4), 0x00000E22)

    def test_cancelled_rollback_still_restores_rebar(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8)
        detail = server._restore_rebar_16g(self.fx.gpu_dir)
        self.assertTrue(detail["changed"])
        server._GPU_CANCEL.set()
        server._rollback_rebar_write(self.fx.gpu_dir, detail)
        cfg = self.fx._read_config()
        self.assertEqual(_get(cfg, 0x428, 4), 0x00000822)
        self.assertEqual(_get(cfg, 0x04, 2), 0x0406)

    def test_sibling_driver_is_reported_in_status_issues(self):
        audio = os.path.join(
            self.fx.root_base, "0000:10:00.0", "0000:11:02.0",
            "0000:13:00.0")
        os.makedirs(audio, exist_ok=True)
        for name, val in (("vendor", "0x8086\n"), ("device", "0xe2f7\n")):
            with open(os.path.join(audio, name), "w") as f:
                f.write(val)
        os.symlink(audio, os.path.join(self.fx.devs, "0000:13:00.0"))
        hda = os.path.join(self.fx.sysroot, "bus", "pci", "drivers",
                           "snd_hda_intel")
        os.makedirs(hda, exist_ok=True)
        os.symlink(hda, os.path.join(audio, "driver"))
        port = self.serve()
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertEqual(code, 200)
        self.assertIn("sibling_driver:0000:13:00.0:snd_hda_intel",
                      st["issues"])
        self.assertEqual(st["health"], "degraded")
        # Late topology refusal after writes becomes manual-required.
        disc = server._discover_gpu()
        with self.assertRaises(server.GpuManualRequired) as cm:
            server._late_unbind_all_below_root(
                disc, [], lambda name, fn: fn())
        self.assertEqual(cm.exception.reason, "sibling_driver")

    def test_discovery_errors_refuse_instead_of_escalating(self):
        real_listdir = os.listdir

        def fake_listdir(path):
            if str(path).endswith(os.path.join("bus", "pci", "devices")):
                raise OSError(errno.EIO, "device tree unreadable")
            return real_listdir(path)

        port = self.serve()
        with mock.patch.object(server.os, "listdir", side_effect=fake_listdir):
            code, st = self.request(port, "GET", "/gpu/status")
            self.assertEqual(code, 200)
            self.assertIn("discovery_error", st["issues"])
            self.assertTrue(st["discovery_error"])
            code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 412, body)
        self.assertEqual(body["code"], "config_error")
        self.assertEqual(self.fx.events, [])

    def test_pm_reset_rebinds_sibling_refused_before_remove(self):
        self.fx.make_gpu("0000:12:00.0", readable=False)
        reset_real = os.path.realpath(
            os.path.join(self.fx.root_base, "reset"))
        orig_fake = self.fx.fake_write
        added = {"done": False}

        def fake(path, value):
            r = orig_fake(path, value)
            if not added["done"] and os.path.realpath(path) == reset_real:
                added["done"] = True
                audio = os.path.join(
                    self.fx.root_base, "0000:10:00.0", "0000:11:02.0",
                    "0000:13:00.0")
                os.makedirs(audio, exist_ok=True)
                for name, val in (("vendor", "0x8086\n"),
                                  ("device", "0xe2f7\n")):
                    with open(os.path.join(audio, name), "w") as f:
                        f.write(val)
                os.symlink(audio, os.path.join(
                    self.fx.devs, "0000:13:00.0"))
                hda = os.path.join(
                    self.fx.sysroot, "bus", "pci", "drivers",
                    "snd_hda_intel")
                os.makedirs(hda, exist_ok=True)
                os.symlink(hda, os.path.join(audio, "driver"))
            return r

        server._write_sysfs = fake
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 503, body)
        self.assertEqual(body["code"], "manual_required")
        self.assertEqual(body["reason"], "sibling_driver")
        names = [s["step"] for s in body["steps"]]
        self.assertIn("root_port_pm_reset", names)
        self.assertNotIn("remove_root_port_power", names)
        self.assertFalse(any(n.startswith("root:remove") for n, _ in
                             self.fx.event_names()))

    def test_cancel_during_restore_rebar_rolls_back(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8, driver=None)
        orig_restore = server._restore_rebar_16g

        def restore_and_cancel(devdir):
            detail = orig_restore(devdir)
            server._GPU_CANCEL.set()
            return detail

        port = self.serve()
        with mock.patch.object(server, "_restore_rebar_16g",
                               side_effect=restore_and_cancel):
            code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 504, body)
        self.assertEqual(body["code"], "stuck")
        cfg = self.fx._read_config()
        self.assertEqual(_get(cfg, 0x428, 4), 0x00000822)
        self.assertEqual(_get(cfg, 0x04, 2), 0x0406)
        names = [name for name, _ in self.fx.event_names()]
        self.assertNotIn("root:remove", names)

    def test_late_sibling_after_power_recovery_refuses_quick_reset(self):
        self.fx.make_gpu("0000:12:00.0", size_index=14, readable=False)
        self.fx.pm_reset_restores = True
        reset_real = os.path.realpath(
            os.path.join(self.fx.root_base, "reset"))
        orig_fake = self.fx.fake_write
        added = {"done": False}

        def fake(path, value):
            r = orig_fake(path, value)
            if not added["done"] and os.path.realpath(path) == reset_real:
                added["done"] = True
                audio = os.path.join(
                    self.fx.root_base, "0000:10:00.0", "0000:11:02.0",
                    "0000:13:00.0")
                os.makedirs(audio, exist_ok=True)
                for name, val in (("vendor", "0x8086\n"),
                                  ("device", "0xe2f7\n")):
                    with open(os.path.join(audio, name), "w") as f:
                        f.write(val)
                os.symlink(audio, os.path.join(
                    self.fx.devs, "0000:13:00.0"))
                hda = os.path.join(
                    self.fx.sysroot, "bus", "pci", "drivers",
                    "snd_hda_intel")
                os.makedirs(hda, exist_ok=True)
                os.symlink(hda, os.path.join(audio, "driver"))
            return r

        server._write_sysfs = fake
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 503, body)
        self.assertEqual(body["code"], "manual_required")
        self.assertEqual(body["reason"], "sibling_driver")
        names = [s["step"] for s in body["steps"]]
        self.assertIn("root_port_pm_reset", names)
        self.assertFalse(any(n.startswith("root:reset_subordinate")
                             for n, _ in self.fx.event_names()))

    def test_discovery_error_after_preflight_is_manual_required(self):
        real_listdir = os.listdir
        calls = {"n": 0}

        def flaky_listdir(path):
            if str(path).endswith(os.path.join("bus", "pci", "devices")):
                calls["n"] += 1
                # preflight uses discovery + root-port blocker scan; fail on
                # the next fresh discovery at the start of recovery.
                if calls["n"] > 2:
                    raise OSError(errno.EIO, "device tree unreadable")
            return real_listdir(path)

        port = self.serve()
        with mock.patch.object(server.os, "listdir",
                               side_effect=flaky_listdir):
            code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 503, body)
        self.assertEqual(body["code"], "manual_required")
        self.assertEqual(body["reason"], "discovery_error")
        self.assertEqual(self.fx.events, [])

    def test_cancel_between_remove_and_rescan_still_rescans(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8)
        remove_real = os.path.realpath(
            os.path.join(self.fx.root_base, "remove"))
        orig_fake = self.fx.fake_write

        def fake(path, value):
            is_remove = os.path.realpath(path) == remove_real
            r = orig_fake(path, value)
            if is_remove:
                # Simulate timeout/cancel landing right after removal.
                server._GPU_CANCEL.set()
            return r

        server._write_sysfs = fake
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 504, body)
        self.assertEqual(body["code"], "stuck")
        names = [s["step"] for s in body["steps"]]
        self.assertIn("remove_root_port", names)
        self.assertIn("rescan", names)
        events = [n for n, _ in self.fx.event_names()]
        self.assertIn("root:remove", events)
        self.assertIn("rescan", events)
        code, st = self.request(port, "GET", "/gpu/status")
        self.assertEqual(code, 200)
        self.assertTrue(st["root_port_present"])
        self.assertTrue(st["present"])

    def test_sibling_after_final_rescan_is_manual_required(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8)
        rescan_real = os.path.realpath(
            os.path.join(self.fx.sysroot, "bus", "pci", "rescan"))
        orig_fake = self.fx.fake_write
        added = {"done": False}

        def fake(path, value):
            r = orig_fake(path, value)
            if not added["done"] and os.path.realpath(path) == rescan_real:
                added["done"] = True
                audio = os.path.join(
                    self.fx.root_base, "0000:10:00.0", "0000:11:02.0",
                    "0000:13:00.0")
                os.makedirs(audio, exist_ok=True)
                for name, val in (("vendor", "0x8086\n"),
                                  ("device", "0xe2f7\n")):
                    with open(os.path.join(audio, name), "w") as f:
                        f.write(val)
                os.symlink(audio, os.path.join(
                    self.fx.devs, "0000:13:00.0"))
                hda = os.path.join(
                    self.fx.sysroot, "bus", "pci", "drivers",
                    "snd_hda_intel")
                os.makedirs(hda, exist_ok=True)
                os.symlink(hda, os.path.join(audio, "driver"))
            return r

        server._write_sysfs = fake
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 503, body)
        self.assertEqual(body["code"], "manual_required")
        self.assertEqual(body["reason"], "sibling_driver")
        names = [s["step"] for s in body["steps"]]
        self.assertIn("rescan", names)
        self.assertNotIn("wait_drm_after_rescan", names)
        self.assertNotIn("verify_after_rescan", names)

    def test_foreign_driver_after_reenumeration_is_manual_required(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8)
        rescan_real = os.path.realpath(
            os.path.join(self.fx.sysroot, "bus", "pci", "rescan"))
        orig_fake = self.fx.fake_write
        other = os.path.join(self.fx.sysroot, "bus", "pci", "drivers",
                             "other")
        os.makedirs(other, exist_ok=True)

        def fake(path, value):
            r = orig_fake(path, value)
            if os.path.realpath(path) == rescan_real and self.fx.gpu_dir:
                link = os.path.join(self.fx.gpu_dir, "driver")
                if os.path.lexists(link):
                    os.unlink(link)
                os.symlink(other, link)
            return r

        server._write_sysfs = fake
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 503, body)
        self.assertEqual(body["code"], "manual_required")
        self.assertEqual(body["reason"], "sibling_driver")
        self.assertNotIn("bind_after_rescan",
                         [s["step"] for s in body["steps"]])

    def test_post_power_tier_config_not_writable_is_manual_required(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8, readable=False)
        self.fx.pm_reset_restores = True
        cfg_path = os.path.realpath(
            os.path.join(self.fx.gpu_dir, "config"))
        orig_probe = server._sysfs_writable

        def probe(path):
            if os.path.realpath(path) == cfg_path:
                return False, OSError(errno.EROFS, "Read-only file system",
                                      path)
            return orig_probe(path)

        server._sysfs_writable = probe
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 503, body)
        self.assertEqual(body["code"], "manual_required")
        self.assertEqual(body["reason"], "config_error")
        names = [s["step"] for s in body["steps"]]
        self.assertIn("root_port_pm_reset", names)
        self.assertNotIn("remove_root_port", names)
        self.assertFalse(any(n.startswith("root:remove") for n, _ in
                             self.fx.event_names()))


    def test_recover_quick_pre_reset_failure_not_false_success(self):
        # Tier 1 failure before reset_subordinate must not return 200 just
        # because the unbind failed and the card is still structurally healthy.
        self.fx.make_gpu("0000:12:00.0", size_index=14)
        unbind_real = os.path.realpath(
            os.path.join(self.fx.drvdir, "unbind"))
        orig_fake = self.fx.fake_write

        def fail_unbind(path, value):
            if os.path.realpath(path) == unbind_real:
                self.fx.events.append((unbind_real, value.strip()))
                raise OSError(errno.EIO, "unbind failed", path)
            return orig_fake(path, value)

        server._write_sysfs = fail_unbind
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 500, body)
        self.assertEqual(body["code"], "reset_failed")
        names = [s["step"] for s in body["steps"]]
        self.assertIn("unbind", names)
        self.assertNotIn("reset_subordinate", names)
        self.assertNotIn("root:reset_subordinate",
                         [n for n, _ in self.fx.event_names()])

    def test_recover_post_rescan_bind_failure_is_manual_required(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8)
        self.fx.auto_bind_on_rescan = False
        port = self.serve()
        with mock.patch.object(
                server, "_bind_with_retry",
                side_effect=server.GpuError("bind failed")):
            code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 503, body)
        self.assertEqual(body["code"], "manual_required")
        self.assertEqual(body["reason"], "bind_after_rescan_failed")
        names = [s["step"] for s in body["steps"]]
        self.assertIn("bind_after_rescan", names)
        self.assertNotIn("wait_bind_after_rescan", names)

    def test_recover_post_rescan_wait_bind_failure_is_manual_required(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8)
        self.fx.auto_bind_on_rescan = False
        server.GPU_BIND_TIMEOUT = 0.05
        port = self.serve()
        with mock.patch.object(server, "_bind_with_retry",
                               return_value="pretend"):
            code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 503, body)
        self.assertEqual(body["code"], "manual_required")
        self.assertEqual(body["reason"], "bind_after_rescan_failed")
        names = [s["step"] for s in body["steps"]]
        self.assertIn("wait_bind_after_rescan", names)
        self.assertNotIn("wait_drm_after_rescan", names)

    def test_recover_post_rescan_drm_failure_is_manual_required(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8)
        server.GPU_DRM_TIMEOUT = 0.05
        port = self.serve()
        with mock.patch.object(server, "_drm_nodes", return_value=[]), \
                mock.patch.object(server, "_drm_class_info",
                                  return_value=([], [])):
            code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 503, body)
        self.assertEqual(body["code"], "manual_required")
        self.assertEqual(body["reason"], "drm_after_rescan_failed")
        names = [s["step"] for s in body["steps"]]
        self.assertIn("wait_drm_after_rescan", names)
        self.assertNotIn("verify_after_rescan", names)

    def test_recover_pm_reset_failure_falls_back_to_remove_rescan(self):
        self.fx.make_gpu("0000:12:00.0", readable=False)
        self.fx.pm_reset_fails = True
        self.fx.next_bdf = "0000:16:00.0"
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 200, body)
        self.assertEqual(body["tier"], "power_recovery")
        self.assertEqual(body["device"], "0000:16:00.0")
        steps = {s["step"]: s for s in body["steps"]}
        self.assertFalse(steps["root_port_pm_reset"]["ok"])
        self.assertTrue(steps["remove_root_port_power"]["ok"])
        self.assertTrue(steps["rescan_after_power"]["ok"])
        self.assertTrue(steps["wait_reenumerate_power"]["ok"])

    def test_timeout_during_remove_reports_pending_rescan(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8)
        remove_real = os.path.realpath(
            os.path.join(self.fx.root_base, "remove"))
        started = threading.Event()
        done = threading.Event()
        orig_fake = self.fx.fake_write

        def fake(path, value):
            real = os.path.realpath(path)
            if real == remove_real:
                self.fx.events.append((real, value.strip()))
                started.set()
                while not server._GPU_STUCK:
                    threading.Event().wait(0.01)
                done.set()
                raise OSError(errno.EIO, "late remove failure", path)
            return orig_fake(path, value)

        server._write_sysfs = fake
        server.GPU_RESET_TIMEOUT = 0.1
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 504, body)
        self.assertEqual(body["code"], "stuck")
        self.assertIn("root-port remove/rescan critical section",
                      body["error"])
        self.assertIn("Do not power-cycle first", body["error"])
        self.assertIn("remove_root_port", body["error"])
        self.assertTrue(started.wait(2))
        self.assertTrue(done.wait(2))

    def test_rescan_failure_after_remove_reports_pending_rescan(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8)
        rescan_real = os.path.realpath(
            os.path.join(self.fx.sysroot, "bus", "pci", "rescan"))
        orig_fake = self.fx.fake_write

        def fake(path, value):
            real = os.path.realpath(path)
            if real == rescan_real:
                self.fx.events.append((real, value.strip()))
                raise OSError(errno.EIO, "rescan failed", path)
            return orig_fake(path, value)

        server._write_sysfs = fake
        port = self.serve()
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 500, body)
        self.assertEqual(body["code"], "reset_failed")
        self.assertTrue(body.get("pending_rescan"))
        self.assertIn("Do not power-cycle first", body["error"])
        steps = {s["step"]: s for s in body["steps"]}
        self.assertTrue(steps["remove_root_port"]["ok"])
        self.assertFalse(steps["rescan"]["ok"])

    def test_timeout_after_reenumerate_reports_unblock_recover(self):
        self.fx.make_gpu("0000:12:00.0", size_index=8)
        server.GPU_RESET_TIMEOUT = 1.0
        server.GPU_DRM_TIMEOUT = 5
        port = self.serve()
        with mock.patch.object(server, "_drm_nodes", return_value=[]), \
                mock.patch.object(server, "_drm_class_info",
                                  return_value=([], [])):
            code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 504, body)
        self.assertEqual(body["code"], "stuck")
        self.assertIn("re-enumerated", body["error"])
        self.assertIn("POST /gpu/unblock", body["error"])
        self.assertIn("POST /gpu/recover", body["error"])
        self.assertIn("do not power-cycle", body["error"])

    def test_invalid_gpu_config_returns_500_config_error(self):
        port = self.serve()
        events_before = list(self.fx.events)
        server.GPU_BDF = "0000:zz:00.0"
        code, body = self.request(port, "POST", "/gpu/reset")
        self.assertEqual(code, 500, body)
        self.assertEqual(body["code"], "config_error")
        server.GPU_BDF = ""
        server.GPU_ROOT_PORT = "not-a-bdf"
        code, body = self.request(port, "POST", "/gpu/recover")
        self.assertEqual(code, 500, body)
        self.assertEqual(body["code"], "config_error")
        self.assertEqual(self.fx.events, events_before)


if __name__ == "__main__":
    unittest.main()
