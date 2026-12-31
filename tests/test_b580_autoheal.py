"""Read-only/simulation tests for the host-side b580-autoheal.sh script.

No real /sys, setpci, dmesg or state paths are touched: each test builds a
temporary sysfs tree, fake setpci/dmesg shims, and a temp state directory.
"""
import fcntl
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "scripts", "b580-autoheal.sh")


def put_little(path, offset, value, size):
    with open(path, "r+b") as f:
        f.seek(offset)
        f.write(int(value).to_bytes(size, "little"))


class AutohealScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="b580-autoheal-test-")
        self.sysroot = os.path.join(self.tmp, "sys")
        self.devs = os.path.join(self.sysroot, "bus", "pci", "devices")
        self.drvdir = os.path.join(
            self.sysroot, "bus", "pci", "drivers", "xe")
        self.root_base = os.path.join(
            self.sysroot, "devices", "pci0000:00", "0000:00:03.1")
        self.gpu_dir = os.path.join(self.root_base, "0000:12:00.0")
        self.dev_dri = os.path.join(self.tmp, "dev-dri")
        self.state_dir = os.path.join(self.tmp, "state")
        self.bin = os.path.join(self.tmp, "bin")
        for d in (self.devs, self.drvdir, self.gpu_dir, self.dev_dri,
                  self.state_dir, self.bin,
                  os.path.join(self.sysroot, "class", "drm", "card0"),
                  os.path.join(self.sysroot, "class", "drm", "renderD128")):
            os.makedirs(d, exist_ok=True)
        for name in ("bind", "unbind"):
            open(os.path.join(self.drvdir, name), "w").close()
        with open(os.path.join(self.sysroot, "bus", "pci", "rescan"),
                  "w") as f:
            f.write("0\n")
        os.symlink(self.root_base,
                   os.path.join(self.devs, "0000:00:03.1"))
        os.symlink(self.gpu_dir,
                   os.path.join(self.devs, "0000:12:00.0"))
        for name in ("reset_subordinate", "remove", "reset"):
            with open(os.path.join(self.root_base, name), "w") as f:
                f.write("0\n")
        for name, val in (("vendor", "0x8086\n"),
                          ("device", "0xe20b\n"),
                          ("power_state", "D0\n")):
            with open(os.path.join(self.gpu_dir, name), "w") as f:
                f.write(val)
        os.symlink(self.drvdir, os.path.join(self.gpu_dir, "driver"))
        with open(os.path.join(self.gpu_dir, "resource"), "w") as f:
            f.write(
                "0x00000000c0000000 0x00000000c0ffffff "
                "0x0000000000140204\n"
                "0x0000000000000000 0x0000000000000000 "
                "0x0000000000000000\n"
                "0x0000000c00000000 0x0000000fffffffff "
                "0x000000000014220c\n")
        self.config = os.path.join(self.gpu_dir, "config")
        with open(self.config, "wb") as f:
            f.write(bytes(4096))
        put_little(self.config, 0x00, 0xE20B8086, 4)
        put_little(self.config, 0x04, 0x0406, 2)
        put_little(self.config, 0x100, 0x0001 | (1 << 16) | (0x420 << 20), 4)
        put_little(self.config, 0x420, 0x15 | (1 << 16), 4)
        put_little(self.config, 0x424, 0x7F000, 4)
        put_little(self.config, 0x428, 0x00000E22, 4)
        os.symlink(self.gpu_dir,
                   os.path.join(self.sysroot, "class", "drm", "card0",
                                "device"))
        os.symlink(self.gpu_dir,
                   os.path.join(self.sysroot, "class", "drm", "renderD128",
                                "device"))
        for name, minor in (("card0", 0), ("renderD128", 128)):
            with open(os.path.join(self.sysroot, "class", "drm", name,
                                   "dev"), "w") as f:
                f.write(f"226:{minor}\n")
        os.mknod(os.path.join(self.dev_dri, "renderD128"),
                 stat.S_IFCHR | 0o666, os.makedev(226, 128))
        self._write_shims()

    def _write_shims(self):
        setpci = os.path.join(self.bin, "setpci")
        with open(setpci, "w") as f:
            f.write("""#!/usr/bin/env python3
import os, sys
cfg = os.environ["FAKE_PCI_CONFIG"]
args = sys.argv[1:]
args = [a for a in args if a != "-s"]
args = args[1:] if args else []
spec = args[0]
if "=" in spec:
    off_s, val_s = spec.split("=", 1)
    width = 4 if off_s.endswith(".l") else 2
    off = int(off_s.split(".")[0], 0)
    val = int(val_s, 16)
    with open(cfg, "r+b") as f:
        f.seek(off)
        f.write(val.to_bytes(width, "little"))
    sys.exit(0)
width = 4 if spec.endswith(".l") else 2
off = int(spec.split(".")[0], 0)
with open(cfg, "rb") as f:
    f.seek(off)
    data = f.read(width)
if len(data) != width:
    sys.exit(1)
val = int.from_bytes(data, "little")
print(f"{val:08x}" if width == 4 else f"{val:04x}")
""")
        os.chmod(setpci, 0o755)
        dmesg = os.path.join(self.bin, "dmesg")
        with open(dmesg, "w") as f:
            f.write("""#!/bin/sh
echo "[   10.000000] Initialized xe 0000:12:00.0: for 0000:12:00.0"
""")
        os.chmod(dmesg, 0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _env(self, extra_conf=None):
        conf = os.path.join(self.tmp, "autoheal.conf")
        with open(conf, "w") as f:
            f.write(f'PATH="{self.bin}:$PATH"\n')
            f.write("SETTLE_SEC=0\nRESCAN_WAIT_SEC=0\n")
            if extra_conf:
                f.write(extra_conf)
                if not extra_conf.endswith("\n"):
                    f.write("\n")
        env = os.environ.copy()
        env.update({
            "SYSFS": self.sysroot,
            "DEV_DRI_DIR": self.dev_dri,
            "STATE_DIR": self.state_dir,
            "LOG_FILE": os.path.join(self.tmp, "autoheal.log"),
            "B580_CONFIG_FILE": conf,
            "FAKE_PCI_CONFIG": self.config,
        })
        return env

    def run_script(self, *args, extra_conf=None):
        env = self._env(extra_conf)
        return subprocess.run(
            ["bash", SCRIPT, *args], env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)

    def run_functions(self, body, extra_conf=None):
        """Run selected shell functions from the script without its main
        argument parser, against the same fake sysfs/shims."""
        with open(SCRIPT, encoding="utf-8") as f:
            text = f.read()
        marker = "\nwhile [ $# -gt 0 ]; do"
        prefix = text.split(marker, 1)[0]
        harness = os.path.join(self.tmp, "functions-harness.sh")
        with open(harness, "w") as f:
            f.write(prefix)
            f.write("\n")
            f.write(body)
            f.write("\n")
        env = self._env(extra_conf)
        return subprocess.run(
            ["bash", harness], env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)

    def read_state(self):
        with open(os.path.join(self.state_dir, "state")) as f:
            return dict(line.strip().split("=", 1)
                        for line in f if "=" in line)

    def write_state(self, **fields):
        with open(os.path.join(self.state_dir, "state"), "w") as f:
            for k, v in fields.items():
                f.write(f"{k}={v}\n")

    def make_sibling(self, bdf="0000:13:00.0", drv="snd_hda_intel"):
        audio = os.path.join(
            self.root_base, "0000:10:00.0", "0000:11:02.0", bdf)
        os.makedirs(audio, exist_ok=True)
        for name, val in (("vendor", "0x8086\n"), ("device", "0xe2f7\n")):
            with open(os.path.join(audio, name), "w") as f:
                f.write(val)
        os.symlink(audio, os.path.join(self.devs, bdf))
        drvdir = os.path.join(self.sysroot, "bus", "pci", "drivers", drv)
        os.makedirs(drvdir, exist_ok=True)
        os.symlink(drvdir, os.path.join(audio, "driver"))

    def test_status_healthy(self):
        p = self.run_script("status")
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("HEALTHY", p.stdout)
        self.assertIn("config_readable=1", p.stdout)
        self.assertIn("bar2=16GiB", p.stdout)
        self.assertIn("pending_restart=0", p.stdout)

    def test_status_detects_unreadable_config_and_d3cold(self):
        with open(self.config, "wb") as f:
            f.write(b"")
        with open(os.path.join(self.gpu_dir, "power_state"), "w") as f:
            f.write("D3cold\n")
        p = self.run_script("status")
        self.assertEqual(p.returncode, 1, (p.stdout, p.stderr))
        self.assertIn("config_unreadable", p.stdout)
        self.assertIn("power_D3cold", p.stdout)
        self.assertIn("config_readable=0", p.stdout)

    def test_status_detects_outside_gpu_and_refuses_heal(self):
        outside = os.path.join(
            self.sysroot, "devices", "pci0000:00", "0000:08:00.0",
            "0000:0a:00.0")
        os.makedirs(outside, exist_ok=True)
        with open(os.path.join(outside, "vendor"), "w") as f:
            f.write("0x8086\n")
        with open(os.path.join(outside, "device"), "w") as f:
            f.write("0xe20b\n")
        os.symlink(outside, os.path.join(self.devs, "0000:0a:00.0"))
        p = self.run_script("status")
        self.assertEqual(p.returncode, 1, (p.stdout, p.stderr))
        self.assertIn("gpu_outside_root_port", p.stdout)
        self.assertIn("0000:0a:00.0", p.stdout)
        self.assertNotIn("identity_or_config_unreadable", p.stdout)

    def test_unblock_clears_failure_block_and_cooldown(self):
        with open(os.path.join(self.state_dir, "state"), "w") as f:
            f.write("BOOT_ID=old\nLAST_ATTEMPT_EPOCH=12345\n"
                    "LAST_ALERT_EPOCH=12345\nFAIL_COUNT=3\nBLOCKED=1\n"
                    "BLOCKED_REASON=test\nLAST_ACTION=heal_failed\n")
        p = self.run_script("unblock")
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        with open(os.path.join(self.state_dir, "state")) as f:
            state = dict(line.strip().split("=", 1)
                         for line in f if "=" in line)
        self.assertEqual(state["BLOCKED"], "0")
        self.assertEqual(state["FAIL_COUNT"], "0")
        self.assertEqual(state["LAST_ATTEMPT_EPOCH"], "0")
        self.assertEqual(state["LAST_ALERT_EPOCH"], "0")

    def test_status_dmesg_unavailable_warns_and_exits_nonzero(self):
        dmesg = os.path.join(self.bin, "dmesg")
        with open(dmesg, "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(dmesg, 0o755)
        p = self.run_script("status")
        self.assertEqual(p.returncode, 1, (p.stdout, p.stderr))
        self.assertIn("WARN", p.stdout)
        self.assertIn("dmesg_unavailable", p.stdout)
        self.assertIn("dmesg_ok=0", p.stdout)

    def test_autoheal_dmesg_unavailable_does_not_clear_state(self):
        dmesg = os.path.join(self.bin, "dmesg")
        with open(dmesg, "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(dmesg, 0o755)
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot = f.read().strip()
        self.write_state(BOOT_ID=boot, FAIL_COUNT=2, BLOCKED=1,
                         BLOCKED_REASON="previous", LAST_ACTION="x")
        p = self.run_script("autoheal")
        self.assertEqual(p.returncode, 1, (p.stdout, p.stderr))
        self.assertIn("dmesg unavailable", p.stderr)
        st = self.read_state()
        self.assertEqual(st["BLOCKED"], "1")
        self.assertEqual(st["FAIL_COUNT"], "2")

    def test_autoheal_workload_hook_unknown_exit_refuses_before_writes(self):
        with open(os.path.join(self.gpu_dir, "power_state"), "w") as f:
            f.write("D3cold\n")
        with open(self.config, "wb") as f:
            f.write(b"")
        p = self.run_script(
            "autoheal", extra_conf='WORKLOAD_STATUS_CMD="exit 3"')
        self.assertEqual(p.returncode, 1, (p.stdout, p.stderr))
        self.assertIn("cannot determine whether the GPU workload is running",
                      p.stderr)
        self.assertEqual(self.read_state()["LAST_ACTION"],
                         "workload_status_unknown")
        with open(os.path.join(self.tmp, "autoheal.log")) as f:
            log = f.read()
        self.assertNotIn("unbind:", log)
        with open(os.path.join(self.drvdir, "unbind")) as f:
            self.assertEqual(f.read(), "")
        with open(os.path.join(self.root_base, "reset_subordinate")) as f:
            self.assertEqual(f.read().strip(), "0")

    def test_autoheal_sibling_driver_refuses_before_writes(self):
        self.make_sibling()
        p = self.run_script(
            "autoheal", extra_conf='WORKLOAD_STATUS_CMD="exit 1"')
        self.assertEqual(p.returncode, 1, (p.stdout, p.stderr))
        with open(os.path.join(self.tmp, "autoheal.log")) as f:
            log = f.read()
        self.assertIn("refusing unexpected sibling", log)
        with open(os.path.join(self.drvdir, "unbind")) as f:
            self.assertEqual(f.read(), "")
        with open(os.path.join(self.drvdir, "bind")) as f:
            self.assertEqual(f.read(), "")
        for name in ("reset_subordinate", "remove", "reset"):
            with open(os.path.join(self.root_base, name)) as f:
                self.assertEqual(f.read().strip(), "0")
        with open(os.path.join(self.sysroot, "bus", "pci", "rescan")) as f:
            self.assertEqual(f.read().strip(), "0")

    def test_status_reports_sibling_and_missing_dev_node_warning(self):
        self.make_sibling()
        os.unlink(os.path.join(self.dev_dri, "renderD128"))
        p = self.run_script("status")
        self.assertEqual(p.returncode, 1, (p.stdout, p.stderr))
        self.assertIn("sibling_driver:0000:13:00.0:snd_hda_intel", p.stdout)
        self.assertIn("warnings=", p.stdout)
        self.assertIn("missing_dev_node", p.stdout)
        self.assertNotIn("missing_dev_node", p.stdout.split("issues=")[1]
                         .splitlines()[0])

    def test_unblock_refuses_when_lock_busy(self):
        self.write_state(BOOT_ID="x", FAIL_COUNT=3, BLOCKED=1,
                         BLOCKED_REASON="test", LAST_ACTION="heal_failed")
        lock = os.path.join(self.state_dir, "lock")
        with open(lock, "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            p = self.run_script("unblock")
        self.assertEqual(p.returncode, 1, (p.stdout, p.stderr))
        self.assertIn("cannot unblock now", p.stderr)
        self.assertEqual(self.read_state()["BLOCKED"], "1")

    def test_autoheal_starts_stopped_workload_after_heal_success(self):
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot = f.read().strip()
        self.write_state(BOOT_ID=boot, FAIL_COUNT=0, BLOCKED=0,
                         WORKLOAD_RESTART_PENDING=0, LAST_ACTION="x")
        body = """
set -e
restarted=0
check_health() {
  ISSUES=("fake_issue"); ISSUE_STR="fake_issue"; WARNINGS=()
  DMESG_OK=1; GPU_BDF="0000:12:00.0"; BAR2_BYTES=0
  GPU_DRIVER="xe"; GPU_POWER="D0"
}
heal_hardware() { ISSUES=(); ISSUE_STR="healthy"; return 0; }
workload_running() { return 1; }
workload_start() { restarted=$((restarted + 1)); return 0; }
set +e
cmd_autoheal
echo "autoheal_rc=$?"
echo "restarted=$restarted"
"""
        p = self.run_functions(body)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("autoheal_rc=0", p.stdout)
        self.assertIn("restarted=1", p.stdout)
        st = self.read_state()
        self.assertEqual(st["WORKLOAD_RESTART_PENDING"], "0")
        self.assertEqual(st["LAST_ACTION"], "healed")

    def test_bind_and_rebar_refuse_when_outside_gpu_present(self):
        outside = os.path.join(
            self.sysroot, "devices", "pci0000:00", "0000:08:00.0",
            "0000:0a:00.0")
        os.makedirs(outside, exist_ok=True)
        for name, val in (("vendor", "0x8086\n"), ("device", "0xe20b\n"),
                          ("power_state", "D0\n")):
            with open(os.path.join(outside, name), "w") as f:
                f.write(val)
        os.symlink(outside, os.path.join(self.devs, "0000:0a:00.0"))
        body = """
set +e
find_gpu
echo "err=$GPU_DISCOVERY_ERROR"
gpu_readable; echo "readable_rc=$?"
bind_xe; echo "bind_rc=$?"
validate_rebar_16g; echo "rebar_rc=$?"
"""
        p = self.run_functions(body)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("gpu_outside_root_port", p.stdout)
        self.assertIn("readable_rc=1", p.stdout)
        self.assertIn("bind_rc=1", p.stdout)
        self.assertIn("rebar_rc=1", p.stdout)
        with open(os.path.join(self.drvdir, "bind")) as f:
            self.assertEqual(f.read(), "")
        with open(os.path.join(self.drvdir, "unbind")) as f:
            self.assertEqual(f.read(), "")

    def test_autoheal_pending_restart_is_retried_on_heal_success(self):
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot = f.read().strip()
        self.write_state(BOOT_ID=boot, FAIL_COUNT=0, BLOCKED=0,
                         WORKLOAD_RESTART_PENDING=1, LAST_ACTION="x")
        body = """
set -e
restarted=0
check_health() {
  ISSUES=("fake_issue"); ISSUE_STR="fake_issue"; WARNINGS=()
  DMESG_OK=1; GPU_BDF="0000:12:00.0"; BAR2_BYTES=0
  GPU_DRIVER="xe"; GPU_POWER="D0"
}
heal_hardware() { ISSUES=(); ISSUE_STR="healthy"; return 0; }
workload_running() { return 1; }
workload_start() { restarted=$((restarted + 1)); return 0; }
set +e
cmd_autoheal
echo "autoheal_rc=$?"
echo "restarted=$restarted"
"""
        p = self.run_functions(body)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("autoheal_rc=0", p.stdout)
        self.assertIn("restarted=1", p.stdout)
        st = self.read_state()
        self.assertEqual(st["WORKLOAD_RESTART_PENDING"], "0")
        self.assertEqual(st["LAST_ACTION"], "healed")

    def test_find_gpu_unreadable_tree_sets_discovery_error(self):
        p = self.run_functions(
            'SYSFS="$SYSFS/missing"; find_gpu; '
            'echo "err=$GPU_DISCOVERY_ERROR"; echo "root=$ROOT_PRESENT"')
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("pci_devices_unreadable", p.stdout)

    def test_rebar_noop_already_clear_resets_active_and_rollback_checks_bdf(
            self):
        put_little(self.config, 0x04, 0x0404, 2)
        put_little(self.config, 0x428, 0x00000E22, 4)
        body = """
set -e
find_gpu
REBAR_ACTIVE=1
REBAR_BDF=0000:99:00.0
restore_rebar_16g
echo "active=$REBAR_ACTIVE"
echo "bdf=$REBAR_BDF"
echo "cmd=$(pci_read_reg 0x04 w 4)"
echo "ctrl=$(pci_read_reg 0x428 l 8)"
"""
        p = self.run_functions(body)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("active=0", p.stdout)
        self.assertIn("bdf=0000:12:00.0", p.stdout)
        self.assertIn("cmd=0404", p.stdout)
        self.assertIn("ctrl=00000e22", p.stdout)

        put_little(self.config, 0x04, 0x0406, 2)
        put_little(self.config, 0x428, 0x00000822, 4)
        body = """
set +e
find_gpu
REBAR_ACTIVE=1
REBAR_BDF=0000:99:00.0
REBAR_OLD_CMD=0x0406
REBAR_OLD_CTRL=0x822
rollback_rebar_16g
echo "rollback_rc=$?"
echo "cmd=$(pci_read_reg 0x04 w 4)"
echo "ctrl=$(pci_read_reg 0x428 l 8)"
"""
        p = self.run_functions(body)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("rollback_rc=1", p.stdout)
        self.assertIn("cmd=0406", p.stdout)
        self.assertIn("ctrl=00000822", p.stdout)
        with open(os.path.join(self.tmp, "autoheal.log")) as f:
            log = f.read()
        self.assertIn("rollback unavailable", log)

    def test_rebar_noop_still_clears_memory_decode_and_rolls_back(self):
        body = """
set -e
find_gpu
validate_rebar_16g
restore_rebar_16g
echo "after_cmd=$(pci_read_reg 0x04 w 4)"
echo "after_ctrl=$(pci_read_reg 0x428 l 8)"
rollback_rebar_16g
echo "rolled_cmd=$(pci_read_reg 0x04 w 4)"
echo "rolled_ctrl=$(pci_read_reg 0x428 l 8)"
"""
        p = self.run_functions(body)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("after_cmd=0404", p.stdout)
        self.assertIn("after_ctrl=00000e22", p.stdout)
        self.assertIn("rolled_cmd=0406", p.stdout)
        self.assertIn("rolled_ctrl=00000e22", p.stdout)

    def test_autoheal_structural_heal_without_dmesg_does_not_clear_or_restart(
            self):
        # Simulate heal_hardware returning success while dmesg is unavailable:
        # the success path must not clear blocked state or report recovered.
        self.write_state(BOOT_ID="same", FAIL_COUNT=2, BLOCKED=1,
                         BLOCKED_REASON="previous", LAST_ACTION="x")
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot = f.read().strip()
        self.write_state(BOOT_ID=boot, FAIL_COUNT=2, BLOCKED=1,
                         BLOCKED_REASON="previous", LAST_ACTION="x")
        body = """
set -e
restarted=0
check_health() {
  ISSUES=("fake_issue"); ISSUE_STR="fake_issue"; WARNINGS=()
  DMESG_OK=0; GPU_BDF="0000:12:00.0"; BAR2_BYTES=0
  GPU_DRIVER="xe"; GPU_POWER="D0"
}
heal_hardware() { return 0; }
workload_running() { return 1; }
workload_start() { restarted=1; return 0; }
FORCE=1
set +e
cmd_autoheal
echo "autoheal_rc=$?"
echo "restarted=$restarted"
"""
        p = self.run_functions(body)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("autoheal_rc=1", p.stdout)
        self.assertIn("restarted=0", p.stdout)
        self.assertIn("dmesg unavailable", p.stderr)
        st = self.read_state()
        self.assertEqual(st["LAST_ACTION"], "healed_dmesg_unavailable")
        self.assertEqual(st["BLOCKED"], "1")
        self.assertEqual(st["FAIL_COUNT"], "3")

    def test_workload_docker_probe_timeout_and_exec_failure_fail_closed(self):
        docker = os.path.join(self.bin, "docker")
        with open(docker, "w") as f:
            f.write("""#!/bin/sh
case "$1" in
  inspect) echo "timed out"; exit 124 ;;
  info) exit 0 ;;
esac
exit 0
""")
        os.chmod(docker, 0o755)
        body = """
_STRATA=1
set +e
docker_container_ok
echo "inspect_rc=$?"
workload_running
echo "running_rc=$?"
"""
        p = self.run_functions(body, extra_conf='STRATA_CONTAINER="codecontainer"\n')
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("inspect_rc=2", p.stdout)
        self.assertIn("running_rc=2", p.stdout)

        with open(docker, "w") as f:
            f.write("""#!/bin/sh
case "$1" in
  inspect) echo true ;;
  exec) exit 125 ;;
esac
exit 0
""")
        os.chmod(docker, 0o755)
        body = """
set +e
workload_running
echo "running_rc=$?"
"""
        p = self.run_functions(body, extra_conf='STRATA_CONTAINER="codecontainer"\n')
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("running_rc=2", p.stdout)

        # Docker exec error reported on stderr with exit 1 must not be treated
        # as the command's own "absent/stopped" exit status.
        with open(docker, "w") as f:
            f.write("""#!/bin/sh
case "$1" in
  inspect) echo true ;;
  exec) echo "Error response from daemon: exec failed" >&2; exit 1 ;;
esac
exit 0
""")
        os.chmod(docker, 0o755)
        p = self.run_functions(body, extra_conf='STRATA_CONTAINER="codecontainer"\n')
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("running_rc=2", p.stdout)

        # Generic "not found" without the container absence phrase is unknown.
        with open(docker, "w") as f:
            f.write("""#!/bin/sh
case "$1" in
  inspect) echo "Error: context not found" >&2; exit 1 ;;
esac
exit 0
""")
        os.chmod(docker, 0o755)
        p = self.run_functions(body, extra_conf='STRATA_CONTAINER="codecontainer"\n')
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("running_rc=2", p.stdout)

        # A stopped container is confirmed not-running, not unknown.
        with open(docker, "w") as f:
            f.write("""#!/bin/sh
case "$1" in
  inspect) echo false ;;
esac
exit 0
""")
        os.chmod(docker, 0o755)
        body = """
set +e
workload_running
echo "running_rc=$?"
"""
        p = self.run_functions(body, extra_conf='STRATA_CONTAINER="codecontainer"\n')
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("running_rc=1", p.stdout)

        # Starting an absent managed container must fail, not report success.
        body_start = """
set +e
workload_start
echo "start_rc=$?"
"""
        with open(docker, "w") as f:
            f.write("""#!/bin/sh
case "$1" in
  inspect) echo "Error: No such object: codecontainer" >&2; exit 1 ;;
esac
exit 0
""")
        os.chmod(docker, 0o755)
        p = self.run_functions(
            body_start, extra_conf='STRATA_CONTAINER="codecontainer"\n')
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("start_rc=1", p.stdout)

        # Confirmed "no such object" from inspect is absent/stopped (1);
        # a plain inspect error is unknown (2).
        with open(docker, "w") as f:
            f.write("""#!/bin/sh
case "$1" in
  inspect) echo "Error: No such object: codecontainer" >&2; exit 1 ;;
esac
exit 0
""")
        os.chmod(docker, 0o755)
        p = self.run_functions(body, extra_conf='STRATA_CONTAINER="codecontainer"\n')
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("running_rc=1", p.stdout)
        with open(docker, "w") as f:
            f.write("""#!/bin/sh
case "$1" in
  inspect) echo "Error response from daemon: broken" >&2; exit 1 ;;
esac
exit 0
""")
        os.chmod(docker, 0o755)
        p = self.run_functions(body, extra_conf='STRATA_CONTAINER="codecontainer"\n')
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("running_rc=2", p.stdout)

    def test_rebar_size_change_and_rollback(self):
        put_little(self.config, 0x428, 0x00000822, 4)
        body = """
set -e
find_gpu
validate_rebar_16g
restore_rebar_16g
echo "after_cmd=$(pci_read_reg 0x04 w 4)"
echo "after_ctrl=$(pci_read_reg 0x428 l 8)"
rollback_rebar_16g
echo "rolled_cmd=$(pci_read_reg 0x04 w 4)"
echo "rolled_ctrl=$(pci_read_reg 0x428 l 8)"
"""
        p = self.run_functions(body)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("after_cmd=0404", p.stdout)
        self.assertIn("after_ctrl=00000e22", p.stdout)
        self.assertIn("rolled_cmd=0406", p.stdout)
        self.assertIn("rolled_ctrl=00000822", p.stdout)


    def test_status_shows_pending_restart(self):
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot = f.read().strip()
        self.write_state(BOOT_ID=boot, WORKLOAD_RESTART_PENDING=1)
        p = self.run_script("status")
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("pending_restart=1", p.stdout)

    def test_rebar_rollback_uses_recorded_bdf_despite_discovery_error(self):
        # Changed BAR2 back to the pre-restore values first.
        put_little(self.config, 0x04, 0x0404, 2)
        put_little(self.config, 0x428, 0x00000E22, 4)
        outside = os.path.join(
            self.sysroot, "devices", "pci0000:00", "0000:08:00.0",
            "0000:0a:00.0")
        os.makedirs(outside, exist_ok=True)
        for name, val in (("vendor", "0x8086\n"), ("device", "0xe20b\n")):
            with open(os.path.join(outside, name), "w") as f:
                f.write(val)
        os.symlink(outside, os.path.join(self.devs, "0000:0a:00.0"))
        body = """
set +e
find_gpu
echo "discovery=$GPU_DISCOVERY_ERROR"
REBAR_ACTIVE=1
REBAR_BDF=0000:12:00.0
REBAR_CTRL_OFFSET=1064
REBAR_OLD_CMD=0x0406
REBAR_OLD_CTRL=0x822
rollback_rebar_16g
echo "rollback_rc=$?"
echo "cmd=$(pci_read_reg 0x04 w 4)"
echo "ctrl=$(pci_read_reg 0x428 l 8)"
"""
        p = self.run_functions(body)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("discovery=gpu_outside_root_port", p.stdout)
        self.assertIn("rollback_rc=0", p.stdout)
        self.assertIn("cmd=0406", p.stdout)
        self.assertIn("ctrl=00000822", p.stdout)
        with open(os.path.join(self.tmp, "autoheal.log")) as f:
            self.assertIn("rollback applied on 0000:12:00.0", f.read())

    def test_workload_unmanaged_when_container_empty(self):
        body = """
set +e
workload_managed; echo "managed_rc=$?"
workload_running; echo "running_rc=$?"
workload_start; echo "start_rc=$?"
"""
        p = self.run_functions(
            body, extra_conf='STRATA_CONTAINER=""\n')
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("managed_rc=1", p.stdout)
        self.assertIn("running_rc=3", p.stdout)
        self.assertIn("start_rc=0", p.stdout)

    def test_autoheal_unmanaged_workload_does_not_set_pending(self):
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot = f.read().strip()
        self.write_state(BOOT_ID=boot, FAIL_COUNT=0, BLOCKED=0,
                         WORKLOAD_RESTART_PENDING=1, LAST_ACTION="x")
        body = """
set -e
check_health() {
  ISSUES=("fake_issue"); ISSUE_STR="fake_issue"; WARNINGS=()
  DMESG_OK=1; GPU_BDF="0000:12:00.0"; BAR2_BYTES=0
  GPU_DRIVER="xe"; GPU_POWER="D0"
}
heal_hardware() { ISSUES=(); ISSUE_STR="healthy"; return 0; }
set +e
cmd_autoheal
echo "autoheal_rc=$?"
"""
        p = self.run_functions(
            body, extra_conf='STRATA_CONTAINER=""\n')
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("autoheal_rc=0", p.stdout)
        st = self.read_state()
        self.assertEqual(st["WORKLOAD_RESTART_PENDING"], "0")
        self.assertEqual(st["LAST_ACTION"], "healed")

    def test_autoheal_lock_busy_exits_75(self):
        lock = os.path.join(self.state_dir, "lock")
        with open(lock, "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            p = self.run_script("autoheal", "--quiet")
        self.assertEqual(p.returncode, 75, (p.stdout, p.stderr))
        self.assertIn("lock", p.stderr)
        self.assertIn("another check/heal/unblock is running", p.stderr)

    def test_autoheal_pending_restart_alert_rate_limited(self):
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot = f.read().strip()
        body = """
set -e
restarted=0
check_health() {
  ISSUES=(); ISSUE_STR="healthy"; WARNINGS=()
  DMESG_OK=1; GPU_BDF="0000:12:00.0"; BAR2_BYTES=0
  GPU_DRIVER="xe"; GPU_POWER="D0"
}
workload_start() { restarted=$((restarted + 1)); return 1; }
set +e
cmd_autoheal
echo "autoheal_rc=$?"
echo "restarted=$restarted"
"""
        self.write_state(BOOT_ID=boot, FAIL_COUNT=0, BLOCKED=0,
                         WORKLOAD_RESTART_PENDING=1,
                         LAST_ALERT_EPOCH=9999999999, LAST_ACTION="x")
        p = self.run_functions(body)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("autoheal_rc=1", p.stdout)
        self.assertIn("restarted=1", p.stdout)
        self.assertNotIn("pending workload restart failed", p.stderr)
        st = self.read_state()
        self.assertEqual(st["WORKLOAD_RESTART_PENDING"], "1")
        self.assertEqual(st["LAST_ALERT_EPOCH"], "9999999999")
        self.assertEqual(st["LAST_ACTION"], "healthy_workload_start_failed")

        self.write_state(BOOT_ID=boot, FAIL_COUNT=0, BLOCKED=0,
                         WORKLOAD_RESTART_PENDING=1,
                         LAST_ALERT_EPOCH=0, LAST_ACTION="x")
        p = self.run_functions(body)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("autoheal_rc=1", p.stdout)
        self.assertIn("pending workload restart failed", p.stderr)
        st = self.read_state()
        self.assertEqual(st["WORKLOAD_RESTART_PENDING"], "1")
        self.assertGreater(int(st["LAST_ALERT_EPOCH"]), 0)

    def test_workload_start_after_heal_zero_suppresses_pending_restart(self):
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot = f.read().strip()
        self.write_state(BOOT_ID=boot, FAIL_COUNT=0, BLOCKED=0,
                         WORKLOAD_RESTART_PENDING=1, LAST_ALERT_EPOCH=0,
                         LAST_ACTION="x")
        body = """
set -e
restarted=0
check_health() {
  ISSUES=(); ISSUE_STR="healthy"; WARNINGS=()
  DMESG_OK=1; GPU_BDF="0000:12:00.0"; BAR2_BYTES=0
  GPU_DRIVER="xe"; GPU_POWER="D0"
}
workload_start() { restarted=$((restarted + 1)); return 0; }
set +e
cmd_autoheal
echo "autoheal_rc=$?"
echo "restarted=$restarted"
"""
        p = self.run_functions(
            body, extra_conf="WORKLOAD_START_AFTER_HEAL=0\n")
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertIn("autoheal_rc=0", p.stdout)
        self.assertIn("restarted=0", p.stdout)
        st = self.read_state()
        self.assertEqual(st["WORKLOAD_RESTART_PENDING"], "1")
        self.assertEqual(st["LAST_ACTION"], "healthy")
        with open(os.path.join(self.tmp, "autoheal.log")) as f:
            self.assertIn("pending workload restart suppressed", f.read())


if __name__ == "__main__":
    unittest.main()
