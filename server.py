#!/usr/bin/env python3
"""
agent-hardware-control-bridge - a deliberately tiny safe hardware API: optical
drives plus live recovery for the Intel Arc B580.

Optical drives (only block devices with major 11 are ever opened):
  * open / close / cycle the tray   (SCSI START STOP UNIT, LoEj bit)
  * set the spindle read speed      (SCSI SET CD SPEED, KB/s)
  * report what is in the drive     (CDROM_DRIVE_STATUS, capacity,
                                     READ DISC STRUCTURE: ROM vs -R, media ID,
                                     region/copyright info)

GPU (discover 8086:e20b below the dedicated root port 0000:00:03.1; no request
input, BDF is never fixed because it moves across live re-enumeration):
  * GET  /gpu/status                (read-only PCI/DRM/ReBAR state)
  * POST /gpu/reset                 (Tier 1: unbind -> reset_subordinate -> bind)
  * POST /gpu/recover               (tiered live recovery incl. 16GiB ReBAR)
  * POST /gpu/unblock               (clear latched blocked/failure state)

Everything else - reading, imaging, ripping, model serving - is left to the
caller.

No shell, no subprocesses, no docker socket, no request-supplied paths. The
optical device cgroup in compose permits only major 11 / 189; GPU writes are
limited to fixed PCI/sysfs attributes for the discovered B580 under the
dedicated root port. The code below is the only control plane.
"""

import ctypes
import errno
import fcntl
import json
import os
import re
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------

# Optional pin: "DRIVES=/dev/sr0,/dev/sr1". Empty means "whatever /dev/sr*
# exists right now", which is what you want when /dev is bind-mounted and
# drives are added later.
SERVICE = "agent-hardware-control-bridge"
VERSION = "1.2.0"
SCHEMA = "capabilities/v1"

DRIVES = [d.strip() for d in os.environ.get("DRIVES", "").split(",")
          if d.strip()]
LISTEN = os.environ.get("LISTEN", "0.0.0.0")
PORT = int(os.environ.get("PORT", "9000"))

# GPU target: discovered by PCI ID under the configured dedicated root port.
# GPU_BDF is an optional operator-controlled expected/pin value only; empty =
# discover dynamically because BDF moves across live re-enumeration.
GPU_BDF = os.environ.get("GPU_BDF", "").strip()
GPU_ROOT_PORT = os.environ.get("GPU_ROOT_PORT", "0000:00:03.1").strip()
GPU_VENDOR = "0x8086"
GPU_DEVICE = "0xe20b"
GPU_RESET_COOLDOWN = float(os.environ.get("GPU_RESET_COOLDOWN", "60"))
GPU_RESET_SETTLE = float(os.environ.get("GPU_RESET_SETTLE", "2"))
GPU_RESET_TIMEOUT = float(os.environ.get("GPU_RESET_TIMEOUT", "180"))
GPU_PM_RESET_SETTLE = float(os.environ.get("GPU_PM_RESET_SETTLE", "3"))
GPU_REMOVE_SETTLE = float(os.environ.get("GPU_REMOVE_SETTLE", "2"))
GPU_RESCAN_SETTLE = float(os.environ.get("GPU_RESCAN_SETTLE", "6"))
GPU_RESCAN_TIMEOUT = float(os.environ.get("GPU_RESCAN_TIMEOUT", "20"))
GPU_BIND_TIMEOUT = float(os.environ.get("GPU_BIND_TIMEOUT", "10"))
GPU_DRM_TIMEOUT = float(os.environ.get("GPU_DRM_TIMEOUT", "15"))
GPU_VERIFY_TIMEOUT = float(os.environ.get("GPU_VERIFY_TIMEOUT", "20"))
GPU_MAX_FAILURES = int(os.environ.get("GPU_MAX_FAILURES", "3"))
GPU_STATE_DIR = os.environ.get(
    "GPU_STATE_DIR", "/var/lib/agent-hardware-control-bridge")
GPU_STATE_FILE = os.environ.get(
    "GPU_STATE_FILE", os.path.join(GPU_STATE_DIR, "state.json"))
DEV_DRI_DIR = os.environ.get("DEV_DRI_DIR", "/dev/dri")
SYSFS = os.environ.get("SYSFS", "/sys")

EXPECTED_BAR2_BYTES = 16 * 1024 * 1024 * 1024
REBAR_CAP_ID = 0x15
REBAR_BAR2_INDEX = 2
REBAR_BAR2_SIZE_INDEX = 14
REBAR_16G_BIT = 1 << REBAR_BAR2_SIZE_INDEX

# read-speed presets, in KB/s (the unit SET CD SPEED uses: 1000 bytes/s)
PRESETS = {
    "max":       0xFFFF,
    "dvd2x":     2770,
    "dvd4x":     5540,
    "dvd6x":     8310,
    "dvd8x":    11080,
    "bd1x":      4500,
    "bd2x":      9000,
    "bd4x":     18000,
    "bd6x":     27000,
}

# ---------------------------------------------------------------------------
# SCSI generic IO
# ---------------------------------------------------------------------------

SG_IO = 0x2285
SG_DXFER_NONE = -1
SG_DXFER_TO_DEV = -2
SG_DXFER_FROM_DEV = -3

CDROM_DRIVE_STATUS = 0x5326          # ioctl, read-only
BLKGETSIZE64 = 0x80081272            # ioctl, read-only

TRAY_STATES = {0: "no_info", 1: "no_disc", 2: "tray_open",
               3: "not_ready", 4: "disc_ok"}

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


class ScsiError(Exception):
    def __init__(self, msg, errno_=None, status=None):
        super().__init__(msg)
        self.errno = errno_
        self.status = status


class GpuError(Exception):
    def __init__(self, msg, steps=None, pending_rescan=False):
        super().__init__(msg)
        self.steps = steps or []
        self.pending_rescan = bool(pending_rescan)


class GpuConfigError(Exception):
    code = "config_error"


class GpuBusy(Exception):
    code = "busy"


class GpuCooldown(Exception):
    code = "cooldown"

    def __init__(self, msg, retry_after):
        super().__init__(msg)
        self.retry_after = float(retry_after)


class GpuStuck(Exception):
    code = "stuck"

    def __init__(self, msg, steps=None):
        super().__init__(msg)
        self.steps = steps or []


class GpuRefused(Exception):
    def __init__(self, msg, code="config_error", steps=None):
        super().__init__(msg)
        self.code = code
        self.steps = steps or []


class SgIoHdr(ctypes.Structure):
    _fields_ = [
        ("interface_id", ctypes.c_int),
        ("dxfer_direction", ctypes.c_int),
        ("cmd_len", ctypes.c_ubyte),
        ("mx_sb_len", ctypes.c_ubyte),
        ("iovec_count", ctypes.c_ushort),
        ("dxfer_len", ctypes.c_uint),
        ("dxferp", ctypes.c_void_p),
        ("cmdp", ctypes.c_void_p),
        ("sbp", ctypes.c_void_p),
        ("timeout", ctypes.c_uint),
        ("flags", ctypes.c_uint),
        ("pack_id", ctypes.c_int),
        ("usr_ptr", ctypes.c_void_p),
        ("status", ctypes.c_ubyte),
        ("masked_status", ctypes.c_ubyte),
        ("msg_status", ctypes.c_ubyte),
        ("sb_len_wr", ctypes.c_ubyte),
        ("host_status", ctypes.c_ushort),
        ("driver_status", ctypes.c_ushort),
        ("resid", ctypes.c_int),
        ("duration", ctypes.c_uint),
        ("info", ctypes.c_uint),
    ]


def sg_io(dev, cdb, dxfer_len=0, direction=SG_DXFER_NONE, timeout_ms=30000,
          data=None):
    """Issue one CDB. Returns (status, sense_bytes, data_bytes)."""
    try:
        fd = os.open(dev, os.O_RDWR | os.O_NONBLOCK)
    except OSError as e:
        raise ScsiError(f"open {dev}: {e.strerror}", e.errno)
    try:
        cmd = (ctypes.c_ubyte * len(cdb)).from_buffer_copy(bytes(cdb))
        buf = ctypes.create_string_buffer(dxfer_len) if dxfer_len else None
        if buf is not None and data:
            buf.raw = bytes(data)
        sense = ctypes.create_string_buffer(96)
        hdr = SgIoHdr()
        hdr.interface_id = ord("S")
        hdr.dxfer_direction = direction
        hdr.cmd_len = len(cdb)
        hdr.mx_sb_len = 96
        hdr.dxfer_len = dxfer_len
        if buf is not None:
            hdr.dxferp = ctypes.cast(buf, ctypes.c_void_p)
        hdr.cmdp = ctypes.cast(cmd, ctypes.c_void_p)
        hdr.sbp = ctypes.cast(sense, ctypes.c_void_p)
        hdr.timeout = timeout_ms
        try:
            fcntl.ioctl(fd, SG_IO, hdr)
        except OSError as e:
            raise ScsiError(f"SG_IO {dev}: {e.strerror}", e.errno)
        data = buf.raw if buf is not None else b""
        sense_bytes = sense.raw[:hdr.sb_len_wr]
        if hdr.status != 0 or hdr.host_status != 0 or hdr.driver_status != 0:
            raise ScsiError(
                f"SCSI status={hdr.status} host={hdr.host_status} "
                f"driver={hdr.driver_status} sense={sense_bytes.hex()}",
                None, hdr.status)
        return hdr.status, sense_bytes, data
    finally:
        os.close(fd)


def tray_state(dev):
    try:
        fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as e:
        return {"error": e.strerror, "errno": e.errno}
    try:
        v = fcntl.ioctl(fd, CDROM_DRIVE_STATUS, 0)
        return {"code": v, "state": TRAY_STATES.get(v, str(v)),
                "present": v in (3, 4)}
    except OSError as e:
        return {"error": e.strerror, "errno": e.errno}
    finally:
        os.close(fd)


def capacity(dev):
    try:
        fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as e:
        return {"error": e.strerror}
    try:
        n = fcntl.ioctl(fd, BLKGETSIZE64, b"\0" * 8)
        if isinstance(n, bytes):
            n = int.from_bytes(n, "little")
        return {"bytes": n}
    except OSError as e:
        return {"error": e.strerror}
    finally:
        os.close(fd)


def _ascii(bs):
    return re.sub(rb"[^\x20-\x7e]+", b" ", bs).decode("ascii", "replace").strip()


def disc_structure(dev, fmt, alloc=2052, layer=0):
    cdb = bytes([0xAD, 0x00, 0, 0, 0, 0, layer, fmt,
                 (alloc >> 8) & 0xFF, alloc & 0xFF, 0, 0])
    _, _, data = sg_io(dev, cdb, alloc, SG_DXFER_FROM_DEV)
    return data


DVD_CATEGORY = {
    0: "DVD-ROM", 1: "DVD-RAM", 2: "DVD-R", 3: "DVD-RW",
    4: "DVD+RW", 5: "DVD+R", 6: "DVD+R DL", 7: "DVD-R DL",
}


def disc_info(dev):
    out = {}
    try:
        pf = disc_structure(dev, 0x00)
        if len(pf) >= 5:
            cat = pf[4] >> 4
            ver = pf[4] & 0x0F
            out["physical_format"] = {
                "category_code": cat,
                "category": DVD_CATEGORY.get(cat, f"unknown({cat})"),
                "version": ver,
                "raw_header": pf[:8].hex(),
            }
    except ScsiError as e:
        out["physical_format_error"] = str(e)

    for name, fmt in (("adip", 0x11), ("dvd_manufacturer", 0x04)):
        try:
            d = disc_structure(dev, fmt, 2052)
            out[name] = {"printable": _ascii(d[:64]), "hex": d[:32].hex()}
        except ScsiError as e:
            out.setdefault("read_disc_structure_errors", {})[name] = str(e)

    try:
        bd = disc_structure(dev, 0x80, 2052)   # BD: disc information
        out["bd_disc_information"] = {"printable": _ascii(bd[:64]),
                                      "hex": bd[:32].hex()}
    except ScsiError as e:
        out.setdefault("read_disc_structure_errors", {})["bd"] = str(e)
    return out


_SPEED_VARIANT = {}      # device -> (name, kbps) that the drive accepted


def build_set_streaming(kbps, layout="b10"):
    """SET STREAMING with a Type-0 performance descriptor.

    DVD and BD drives take their read speed from this; many ignore SET CD SPEED
    entirely for DVD media. Layout per MMC-6 and libfreemkv:
    end LBA = whole disc, read size (KB) per read time (ms).
    """
    if layout == "b10":          # libfreemkv / MMC-6 as implemented there
        cdb = bytes([0x2B, 0, 0, 0, 0, 0, 0, 0, 0, 0, 28, 0])
    elif layout == "b89":        # allocation length in bytes 8-9
        cdb = bytes([0x2B, 0, 0, 0, 0, 0, 0, 0, 0, 28, 0, 0])
    elif layout == "b23":        # data length in bytes 2-3
        cdb = bytes([0x2B, 0, 0, 28, 0, 0, 0, 0, 0, 0, 0, 0])
    else:
        raise ValueError(layout)
    d = bytearray(28)
    d[8:12] = b"\xff\xff\xff\xff"          # end LBA: the whole disc
    d[12:16] = kbps.to_bytes(4, "big")        # read size, KB
    d[16:20] = (1000).to_bytes(4, "big")      # per 1000 ms
    d[20:24] = kbps.to_bytes(4, "big")
    d[24:28] = (1000).to_bytes(4, "big")
    return cdb, bytes(d)


def set_streaming(dev, kbps, layout="b10"):
    cdb, desc = build_set_streaming(kbps, layout)
    sg_io(dev, cdb, len(desc), SG_DXFER_TO_DEV, data=desc)
    return {"kbps": kbps, "variant": f"set_streaming/{layout}"}


def get_performance(dev):
    """GET PERFORMANCE, Type 0 - the speed the drive actually reports."""
    _, _, d = sg_io(dev, bytes([0xAC, 0x10, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0]),
                    24, SG_DXFER_FROM_DEV)
    if len(d) >= 24:
        kbs = int.from_bytes(d[20:24], "big")
        if kbs:
            return {"kbps": kbs, "mbps": round(kbs / 1000.0, 2),
                    "source": "GET PERFORMANCE"}
    return {"kbps": None, "source": "GET PERFORMANCE unsupported"}


def _speed_cdb(read, write):
    return bytes([0xBB, 0x00, (read >> 8) & 0xFF, read & 0xFF,
                  (write >> 8) & 0xFF, write & 0xFF, 0, 0, 0, 0, 0, 0])


def _speed_cases(kbps):
    """Every write-field convention seen in the wild, plus a pure 'maximum'.

    Drives disagree on read-only media: some want the read value echoed into
    the write field, some want 0xFFFF, some want 0. Rather than guess, try
    them and remember which one the device accepted.
    """
    return [
        ("same", kbps, kbps),
        ("maxwrite", kbps, 0xFFFF),
        ("zerowrite", kbps, 0x0000),
        ("readmax", 0xFFFF, 0xFFFF),
    ]


def speed_matrix(dev, kbps):
    kbps = max(1, min(0xFFFF, int(kbps)))
    out = []
    for layout in ("b10", "b89", "b23"):
        try:
            set_streaming(dev, kbps, layout)
            out.append({"variant": f"set_streaming/{layout}", "ok": True})
        except ScsiError as e:
            out.append({"variant": f"set_streaming/{layout}", "ok": False,
                        "error": str(e)})
    for name, read, write in _speed_cases(kbps):
        try:
            sg_io(dev, _speed_cdb(read, write), 0, SG_DXFER_NONE)
            out.append({"variant": name, "read": read, "write": write,
                        "ok": True})
        except ScsiError as e:
            out.append({"variant": name, "read": read, "write": write,
                        "ok": False, "error": str(e)})
    return kbps, out


def set_speed(dev, kbps):
    kbps = max(1, min(0xFFFF, int(kbps)))
    streaming = None
    try:
        streaming = set_streaming(dev, kbps)
    except ScsiError as e:
        streaming = {"variant": "set_streaming", "error": str(e)}
    cases = _speed_cases(kbps)
    prev = _SPEED_VARIANT.get(dev, (None,))[0]
    if prev:
        cases.sort(key=lambda c: c[0] != prev)      # try the known-good first
    errors = []
    for name, read, write in cases:
        try:
            sg_io(dev, _speed_cdb(read, write), 0, SG_DXFER_NONE)
        except ScsiError as e:
            errors.append(f"{name}: {e}")
            continue
        _SPEED_VARIANT[dev] = (name, kbps)
        return {"kbps": kbps, "variant": name, "read": read, "write": write,
                "set_streaming": streaming}
    if streaming and "error" not in streaming:
        return {"kbps": kbps, "variant": "set_streaming only",
                "set_streaming": streaming,
                "set_cd_speed_errors": errors}
    raise ScsiError("SET STREAMING and every SET CD SPEED variant rejected -- "
                    f"streaming={streaming} | " + " | ".join(errors))


POWER_ON_HOURS = {0x0001: "power_on_hours", 0x0002: "power_cycles",
                  0x0003: "load_count", 0x0004: "load_faults",
                  0x0005: "start_stop", 0x0006: "start_faults"}

LOG_PAGES = {0x01: "write_error_counter", 0x02: "write_error_counter2",
             0x03: "read_error_counter", 0x05: "verify_error_counter",
             0x0D: "temperature"}


def inquiry(dev):
    out = {}
    _, _, d = sg_io(dev, bytes([0x12, 0, 0, 0, 36, 0]), 36, SG_DXFER_FROM_DEV)
    if len(d) >= 36:
        out["vendor"] = d[8:16].decode("ascii", "replace").strip()
        out["model"] = d[16:32].decode("ascii", "replace").strip()
        out["firmware"] = d[32:36].decode("ascii", "replace").strip()
    for page, key in ((0x80, "serial"), (0xB1, "manufacturer_name")):
        try:
            _, _, v = sg_io(dev, bytes([0x12, 0x01, page, 0, 0, 0, 0, 0,
                                        0x00, 0x40, 0]), 64, SG_DXFER_FROM_DEV)
            if len(v) >= 4:
                ln = v[3]
                out[key] = v[4:4 + ln].decode("ascii", "replace").strip()
        except ScsiError:
            pass
    return out


def log_sense(dev, page):
    _, _, d = sg_io(dev, bytes([0x4D, 0x00, 0x40, page, 0, 0, 0, 0x01, 0x00,
                                0x00]), 256, SG_DXFER_FROM_DEV)
    params = []
    i = 4
    while i + 3 <= len(d):
        code = (d[i] << 8) | d[i + 1]
        ln = d[i + 3]
        val = d[i + 4:i + 4 + ln]
        params.append({"code": code, "name": POWER_ON_HOURS.get(code),
                       "value": int.from_bytes(val, "big") if val else None,
                       "hex": val.hex()})
        i += 4 + ln
    return params


def drive_health(dev):
    out = {}
    for page, name in LOG_PAGES.items():
        try:
            out[name] = log_sense(dev, page)
        except ScsiError as e:
            out[name] = {"error": str(e)}
    return out


def current_speed(dev):
    try:
        _, _, d = sg_io(dev, bytes([0xBD, 0, 0, 0, 0, 0, 0, 0, 0, 0]), 8,
                        SG_DXFER_FROM_DEV)
        if len(d) >= 2:
            read = (d[0] << 8) | d[1]
            if 0 < read < 0xFFFF:
                return {"kbps": read, "mbps": round(read / 1000.0, 2),
                        "source": "GET CD SPEED"}
    except ScsiError:
        pass
    return {"kbps": None, "source": "unsupported"}


def profiles(dev):
    _, _, d = sg_io(dev, bytes([0x46, 0x00, 0, 0, 0, 0, 0, 0, 0x02, 0x00,
                                0x00]), 512, SG_DXFER_FROM_DEV)
    feats = []
    i = 4
    while i + 4 <= len(d):
        code = (d[i] << 8) | d[i + 1]
        feats.append(code)
        extra = d[i + 3]
        i += 4 + extra
    out = {"features": [f"0x{c:04x}" for c in feats]}
    try:
        _, _, p = sg_io(dev, bytes([0x46, 0x02, 0, 0, 0, 0, 0, 0, 0x02, 0x00,
                                    0x00]), 512, SG_DXFER_FROM_DEV)
        prof = []
        j = 8
        while j + 4 <= len(p):
            pc = (p[j] << 8) | p[j + 1]
            if pc == 0:
                break
            prof.append(f"0x{pc:04x}")
            j += 4
        out["profiles"] = prof
    except ScsiError as e:
        out["profiles_error"] = str(e)
    return out


COPYRIGHT_TYPES = {0: "none", 1: "CSS", 2: "CPPM", 3: "CPRM"}


def copyright_info(dev):
    d = disc_structure(dev, 0x01, 8)
    out = {"hex": d.hex()}
    if len(d) >= 6:
        cps = d[4] if d[4] < 4 else None
        out["protection"] = COPYRIGHT_TYPES.get(cps, f"unknown({d[4]})")
        out["region_mask"] = d[5]
        out["regions"] = [n + 1 for n in range(8) if d[5] & (1 << n)]
    return out


# --- USB device reset -------------------------------------------------------

USBDEVFS_RESET = 0x5514          # _IO('U', 20)

# Read-only CDBs the generic /scsi endpoint will pass through. Anything that
# can move a tray, change a mode or write to media is deliberately absent.


SCSI_READONLY = {0x00, 0x12, 0x23, 0x25, 0x28, 0x43, 0x46, 0x4A, 0x4D,
                 0x51, 0x5A, 0xA4, 0xA8, 0xAC, 0xAD, 0xBD}


def usb_node(dev):
    """Resolve /dev/srN to its usb device node and sysfs name.

    Done at call time, because the devnum changes on every re-enumeration.
    """
    name = os.path.basename(dev)
    real = os.path.realpath(f"/sys/block/{name}/device")
    m = re.search(r"/(\d+-[\d.]+)/", real)
    if not m:
        raise RuntimeError(f"{dev} does not look like a usb device ({real})")
    usbdev = m.group(1)
    base = f"/sys/bus/usb/devices/{usbdev}"
    bus = int(open(f"{base}/busnum").read().strip())
    num = int(open(f"{base}/devnum").read().strip())
    return usbdev, f"/dev/bus/usb/{bus:03d}/{num:03d}", bus, num


def usb_reset(dev):
    """Reset the USB device behind /dev/srN.

    Two routes, because they need different mounts:
      1. USBDEVFS_RESET on /dev/bus/usb/BBB/DDD   (needs /dev/bus/usb)
      2. write 0 then 1 to .../authorized         (needs that sysfs dir rw)
    The devnum changes on every enumeration, so the node is resolved now.
    """
    usbdev, node, bus, num = usb_node(dev)
    allowed = set()
    for d in discover():
        try:
            allowed.add(usb_node(d)[0])
        except Exception:
            pass
    if usbdev not in allowed:
        raise RuntimeError(f"{usbdev} does not belong to an optical drive;"
                           " refusing to reset it")
    info = {"usb_device": usbdev, "node": node, "bus": bus, "devnum": num}
    err = None
    try:
        fd = os.open(node, os.O_RDWR)
    except OSError as e:
        err = f"open {node}: {e.strerror}"
    else:
        try:
            fcntl.ioctl(fd, USBDEVFS_RESET, 0)
            info["method"] = "usbfs-reset"
            info["note"] = ("device re-enumerates; devnum and possibly the "
                            "/dev/srN number will change")
            return info
        except OSError as e:
            err = f"USBDEVFS_RESET {node}: {e.strerror}"
        finally:
            os.close(fd)

    auth = f"/sys/bus/usb/devices/{usbdev}/authorized"
    try:
        with open(auth, "w") as f:
            f.write("0")
        time.sleep(2)
        with open(auth, "w") as f:
            f.write("1")
        info["method"] = "authorized-toggle"
        return info
    except OSError as e:
        raise RuntimeError(f"{err}; sysfs toggle {auth} also failed: {e}")


def wait_media(dev, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        st = tray_state(dev)
        if st.get("present"):
            return st
        time.sleep(0.5)
    return tray_state(dev)


def recover(dev, wait=4.0):
    """Cheap fix first: cycle the tray. If the drive still sees nothing,
    reset its USB device (a software unplug/replug)."""
    out = {"device": dev, "steps": []}
    out["steps"].append({"step": "tray_cycle",
                         "tray": tray_action(dev, "cycle", wait)})
    if out["steps"][-1]["tray"].get("present"):
        out["result"] = "media present after tray cycle"
        return out
    try:
        out["steps"].append({"step": "usb_reset", "usb": usb_reset(dev)})
    except RuntimeError as e:
        out["steps"].append({"step": "usb_reset", "error": str(e)})
        out["result"] = "tray cycle failed; usb reset unavailable"
        return out
    time.sleep(3)
    out["final_tray"] = wait_media(dev, 20)
    out["result"] = ("media present after usb reset"
                     if out["final_tray"].get("present")
                     else "still not present after usb reset")
    return out


def scsi_read(dev, cdb_hex, length):
    cdb = bytes.fromhex(cdb_hex.replace(" ", ""))
    if not cdb:
        raise ValueError("empty cdb")
    if cdb[0] not in SCSI_READONLY:
        raise ValueError(f"opcode 0x{cdb[0]:02x} is not allowed here "
                         f"(read-only endpoint)")
    if not (0 < length <= 65536):
        raise ValueError("length must be 1..65536")
    _, sense, data = sg_io(dev, cdb, length, SG_DXFER_FROM_DEV)
    return {"cdb": cdb.hex(), "sense": sense.hex(), "len": len(data),
            "hex": data.hex()}


def device_busy(dev):
    """True if another process holds the device open (a rip in progress).

    O_EXCL on a block device fails with EBUSY when someone else has it, which
    is exactly when a tray must not move.
    """
    try:
        fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK | os.O_EXCL)
    except OSError as e:
        return e.errno == errno.EBUSY
    else:
        os.close(fd)
        return False


def allow_removal(dev):
    """PREVENT ALLOW MEDIUM REMOVAL, Prevent=0.

    A previous holder (or the driver) can leave the tray locked, in which case
    START STOP UNIT fails with ASC 0x53 'medium removal prevented'. Clearing it
    first is harmless when nothing was locked.
    """
    try:
        sg_io(dev, bytes([0x1E, 0, 0, 0, 0x00, 0]), 0, SG_DXFER_NONE)
    except ScsiError:
        pass


def tray_action(dev, action, wait=4.0):
    if action in ("open", "cycle"):
        allow_removal(dev)
    if device_busy(dev):
        raise RuntimeError(f"{dev} is in use by another process; refusing")
    if action == "open":
        sg_io(dev, bytes([0x1B, 0, 0, 0, 0x02, 0]))       # LoEj=1 Start=0
    elif action == "close":
        sg_io(dev, bytes([0x1B, 0, 0, 0, 0x03, 0]))       # LoEj=1 Start=1
    elif action == "cycle":
        sg_io(dev, bytes([0x1B, 0, 0, 0, 0x02, 0]))
        time.sleep(max(1.0, float(wait)))
        sg_io(dev, bytes([0x1B, 0, 0, 0, 0x03, 0]))
        # wait for the drive to finish recognising the disc
        for _ in range(40):
            st = tray_state(dev)
            if st.get("present"):
                break
            time.sleep(0.5)
    else:
        raise ValueError(f"unknown action {action!r}")
    return tray_state(dev)


def drv():
    return DRIVES or discover()


def lock_for(dev):
    """One lock per device, created on demand - drives added later get their
    own, and a slow command on one drive never blocks another."""
    with _LOCKS_GUARD:
        lk = _LOCKS.get(dev)
        if lk is None:
            lk = _LOCKS[dev] = threading.Lock()
        return lk


def drive_summary(dev):
    st = tray_state(dev)
    cap = capacity(dev)
    return {"device": dev, "tray": st, "capacity": cap}


# ---------------------------------------------------------------------------
# Intel Arc B580 live recovery (dynamic target under dedicated root port)
# ---------------------------------------------------------------------------

BDF_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")
PENDING_RESCAN_GUIDANCE = (
    "Do not power-cycle first: run a global PCI rescan "
    "(/sys/bus/pci/rescan) or let host autoheal finish, then "
    "POST /gpu/unblock after verifying health")


def _gpu_config_error():
    if not BDF_RE.match(str(GPU_ROOT_PORT or "")):
        return f"invalid GPU_ROOT_PORT configuration: {GPU_ROOT_PORT!r}"
    if GPU_BDF and not BDF_RE.match(str(GPU_BDF)):
        return f"invalid GPU_BDF configuration: {GPU_BDF!r}"
    return None


GPU_LOCK = threading.Lock()
_GPU_STATE_LOCK = threading.Lock()
_GPU_STUCK = False
_GPU_STUCK_SINCE = None
_GPU_RESET_STARTED = None
_GPU_ACTIVE_STEP = None
_GPU_STEPS = None
_GPU_MODE = None
_GPU_STATE = None
_GPU_CANCEL = threading.Event()
_GPU_ACTIVE_BDF = None


class GpuBlocked(Exception):
    code = "manual_required"

    def __init__(self, msg, reason="", steps=None):
        super().__init__(msg)
        self.reason = reason or msg
        self.steps = steps or []


class GpuManualRequired(Exception):
    code = "manual_required"

    def __init__(self, msg, reason="manual_required", steps=None):
        super().__init__(msg)
        self.reason = reason
        self.steps = steps or []


def _sysfs(*parts):
    return os.path.join(SYSFS, *parts)


def _read_attr(path):
    try:
        with open(path, "r", encoding="ascii", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return None


def _write_sysfs(path, value):
    data = value.encode("ascii")
    fd = os.open(path, os.O_WRONLY)
    try:
        n = os.write(fd, data)
        if n != len(data):
            raise OSError(errno.EIO, f"short write to {path}")
    finally:
        os.close(fd)


def _sysfs_writable(path):
    """Probe that a sysfs attribute can be opened for writing without
    writing to it. Catches missing files and read-only mounts before any
    hardware change."""
    try:
        fd = os.open(path, os.O_WRONLY | getattr(os, "O_CLOEXEC", 0))
    except OSError as e:
        return False, e
    os.close(fd)
    return True, None


def _gpu_cancelled():
    ev = _GPU_CANCEL
    return bool(ev is not None and ev.is_set())


def _check_cancelled():
    if _gpu_cancelled():
        raise GpuStuck(
            "GPU recovery timed out; aborted remaining hardware steps")


def _wait_until(pred, timeout, what):
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        _check_cancelled()
        if pred():
            return "ok"
        if time.monotonic() >= deadline:
            raise GpuError(f"timeout waiting for {what}")
        time.sleep(0.25)


def _root_dir():
    return _sysfs("bus/pci/devices", GPU_ROOT_PORT)


def _drv_dir():
    return _sysfs("bus/pci/drivers/xe")


def _rescan_path():
    return _sysfs("bus/pci/rescan")


def _read_driver_name(devdir):
    try:
        return os.path.basename(os.readlink(os.path.join(devdir, "driver")))
    except OSError:
        return None


def _under_root_port(devdir, rootdir):
    try:
        dev_real = os.path.realpath(devdir)
        root_real = os.path.realpath(rootdir)
    except OSError:
        return False
    return bool(root_real) and dev_real.startswith(root_real + os.sep)


def _discover_gpu():
    """Discover the B580 by PCI ID 8086:e20b under GPU_ROOT_PORT.

    Never relies on a remembered BDF: root-port removal/rescan changes it.
    Returns root-port state, all children (for diagnostics), and matching GPU
    device paths. A failure to list the PCI device tree is reported as a
    discovery error rather than being treated as an empty (missing) GPU."""
    rootdir = _root_dir()
    root_present = os.path.isdir(rootdir)
    root_real = os.path.realpath(rootdir) if root_present else None
    children = []
    matches = []
    outside = []
    discovery_error = None
    try:
        names = sorted(os.listdir(_sysfs("bus/pci/devices")))
    except OSError as e:
        names = []
        discovery_error = f"cannot list {_sysfs('bus/pci/devices')}: {e}"
    for name in names:
        if not BDF_RE.match(name):
            continue
        path = _sysfs("bus/pci/devices", name)
        try:
            real = os.path.realpath(path)
        except OSError:
            continue
        vendor = _read_attr(os.path.join(path, "vendor"))
        device = _read_attr(os.path.join(path, "device"))
        is_match = bool(
            vendor and device and
            vendor.lower() == GPU_VENDOR.lower() and
            device.lower() == GPU_DEVICE.lower())
        under_root = bool(
            root_real and real != root_real and
            real.startswith(root_real + os.sep))
        if not under_root:
            if is_match:
                outside.append({
                    "bdf": name,
                    "path": path,
                    "vendor": vendor,
                    "device": device,
                    "driver": _read_driver_name(path),
                    "power_state": _read_attr(
                        os.path.join(path, "power_state")),
                })
            continue
        child = {
            "bdf": name,
            "path": path,
            "vendor": vendor,
            "device": device,
            "driver": _read_driver_name(path),
            "power_state": _read_attr(os.path.join(path, "power_state")),
        }
        children.append(child)
        if is_match:
            matches.append(child)
    gpu = matches[0] if len(matches) == 1 else None
    return {
        "rootdir": rootdir,
        "root_present": root_present,
        "children": children,
        "matches": matches,
        "outside_matches": outside,
        "gpu": gpu,
        "bdf": gpu["bdf"] if gpu else None,
        "devdir": gpu["path"] if gpu else None,
        "discovery_error": discovery_error,
    }


def _root_port_blockers(rootdir, devdir):
    """Drivers bound to other devices below the root port. pcieport bridges
    are expected/inert. If the GPU itself is unreadable so devdir is unknown,
    an xe binding is treated as the target GPU and not as a sibling blocker;
    other drivers (e.g. snd_hda_intel) still fail closed."""
    try:
        root_real = os.path.realpath(rootdir)
        names = os.listdir(_sysfs("bus/pci/devices"))
    except OSError:
        return ["discovery_error"]
    dev_real = os.path.realpath(devdir) if devdir else None
    blockers = []
    for name in names:
        if not BDF_RE.match(name):
            continue
        path = _sysfs("bus/pci/devices", name)
        try:
            real = os.path.realpath(path)
        except OSError:
            continue
        if not real.startswith(root_real + os.sep) or real == root_real:
            continue
        if dev_real and real == dev_real:
            continue
        try:
            drv = os.path.basename(os.readlink(os.path.join(path, "driver")))
        except OSError:
            continue
        if drv == "pcieport":
            continue
        if devdir is None and drv == "xe":
            continue
        blockers.append(f"{name}:{drv}")
    return sorted(blockers)


def _drm_nodes(devdir):
    try:
        return sorted(n for n in os.listdir(os.path.join(devdir, "drm"))
                      if n.startswith(("card", "renderD")))
    except OSError:
        return []


def _drm_class_info(devdir):
    cards, renders = [], []
    target = os.path.realpath(devdir)
    base = _sysfs("class", "drm")
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return cards, renders
    for name in names:
        if re.fullmatch(r"card[0-9]+", name):
            kind = "card"
        elif re.fullmatch(r"renderD[0-9]+", name):
            kind = "render"
        else:
            continue
        entry = os.path.join(base, name)
        try:
            if os.path.realpath(os.path.join(entry, "device")) != target:
                continue
        except OSError:
            continue
        item = {"name": name, "dev": _read_attr(os.path.join(entry, "dev"))}
        (cards if kind == "card" else renders).append(item)
    return cards, renders


def _dev_node_info(name):
    path = os.path.join(DEV_DRI_DIR, name)
    try:
        st = os.stat(path)
        return {"path": path, "exists": True,
                "char_device": stat.S_ISCHR(st.st_mode)}
    except OSError:
        return {"path": path, "exists": False, "char_device": False}


def _bar2_resource(devdir):
    try:
        with open(os.path.join(devdir, "resource"), "r",
                  encoding="ascii", errors="replace") as f:
            lines = f.read().splitlines()
        parts = lines[2].split()
        start = int(parts[0], 16)
        end = int(parts[1], 16)
        flags = int(parts[2], 16)
    except (OSError, IndexError, ValueError):
        return {"start": None, "end": None, "flags": None, "size_bytes": 0}
    if start == 0 and end == 0:
        size = 0
    elif end >= start:
        size = end - start + 1
    else:
        size = 0
    return {"start": start, "end": end, "flags": flags, "size_bytes": size}


def _fmt_bytes(n):
    n = int(n or 0)
    if n >= 1024 ** 3:
        return f"{n // (1024 ** 3)}GiB"
    if n >= 1024 ** 2:
        return f"{n // (1024 ** 2)}MiB"
    if n >= 1024:
        return f"{n // 1024}KiB"
    return f"{n}B"


def _config_path(devdir):
    return os.path.join(devdir, "config")


def _pci_read(devdir, offset, size):
    fd = os.open(_config_path(devdir), os.O_RDONLY)
    try:
        data = os.pread(fd, size, offset)
    finally:
        os.close(fd)
    if len(data) != size:
        raise OSError(errno.EIO,
                      f"short PCI config read at {offset:#x} for {devdir}")
    return data


def _pci_read_word(devdir, offset):
    return int.from_bytes(_pci_read(devdir, offset, 2), "little")


def _pci_read_dword(devdir, offset):
    return int.from_bytes(_pci_read(devdir, offset, 4), "little")


def _pci_write(devdir, offset, data):
    fd = os.open(_config_path(devdir), os.O_RDWR)
    try:
        n = os.pwrite(fd, data, offset)
    finally:
        os.close(fd)
    if n != len(data):
        raise OSError(errno.EIO,
                      f"short PCI config write at {offset:#x} for {devdir}")


def _config_identity_ok(devdir):
    """True only when PCI config space is readable and still reports the
    expected B580 vendor:device. Sysfs vendor/device attributes can outlive an
    unreadable config space (the incident's D3cold/Unknown header type 7f)."""
    try:
        ident = _pci_read_dword(devdir, 0)
    except OSError:
        return False
    vendor = ident & 0xffff
    device = (ident >> 16) & 0xffff
    return (vendor == int(GPU_VENDOR, 16) and
            device == int(GPU_DEVICE, 16))


def _gpu_accessible(discovery):
    """GPU is discoverable, not D3cold, and its config space is readable."""
    gpu = discovery.get("gpu")
    if not discovery.get("root_present") or not gpu:
        return False
    if gpu.get("power_state") == "D3cold":
        return False
    return _config_identity_ok(gpu["path"])


def _find_rebar_bar2(devdir):
    """Walk the PCIe extended capability list and return BAR2's ReBAR
    capability/control offsets and values. No hardcoded config offsets:
    B580 currently reports the ReBAR cap at 0x420 (BAR2 ctrl at 0x428), but
    discovering it is safer and testable."""
    pos = 0x100
    seen = set()
    for _ in range(64):
        if pos in seen or pos < 0x100 or pos > 0x1000 - 4:
            break
        seen.add(pos)
        try:
            header = _pci_read_dword(devdir, pos)
        except OSError:
            return None
        cap_id = header & 0xffff
        nxt = (header >> 20) & 0xfff
        if cap_id == REBAR_CAP_ID:
            try:
                ctrl0 = _pci_read_dword(devdir, pos + 8)
            except OSError:
                return None
            nbars = (ctrl0 >> 5) & 0x7
            for i in range(nbars):
                entry = pos + i * 8
                try:
                    cap_raw = _pci_read_dword(devdir, entry + 4)
                    ctrl = _pci_read_dword(devdir, entry + 8)
                except OSError:
                    return None
                bar_idx = ctrl & 0x7
                if bar_idx == REBAR_BAR2_INDEX:
                    supported = (cap_raw & 0xfffffff0) >> 4
                    return {
                        "cap_offset": entry + 4,
                        "ctrl_offset": entry + 8,
                        "cap_raw": cap_raw,
                        "supported_mask": supported,
                        "ctrl": ctrl,
                        "bar_index": bar_idx,
                        "size_index": (ctrl >> 8) & 0x1f,
                    }
        if nxt == 0 or nxt == pos:
            break
        pos = nxt
    return None


def _rebar_info(devdir):
    try:
        info = _find_rebar_bar2(devdir)
    except OSError:
        return None
    if not info:
        return None
    info = dict(info)
    info["supported_16g"] = bool(info["supported_mask"] & REBAR_16G_BIT)
    info["size_bytes"] = (1 << (info["size_index"] + 20)
                          if info["size_index"] < 32 else 0)
    return info


def _root_port_resource(devdir):
    """Best-effort bridge info; root-port config read needs CAP_SYS_ADMIN,
    which the sidecar has. Missing/unsupported info is reported as None."""
    info = {
        "prefetch_window": None,
        "link_speed": _read_attr(os.path.join(devdir,
                                              "current_link_speed")),
        "link_width": _read_attr(os.path.join(devdir,
                                              "current_link_width")),
        "max_link_speed": _read_attr(os.path.join(devdir,
                                                  "max_link_speed")),
        "max_link_width": _read_attr(os.path.join(devdir,
                                                  "max_link_width")),
    }
    try:
        pref_base = _pci_read_word(devdir, 0x24)
        pref_limit = _pci_read_word(devdir, 0x26)
        base_hi = _pci_read_dword(devdir, 0x28)
        limit_hi = _pci_read_dword(devdir, 0x2c)
    except OSError:
        return info
    if (pref_base & 0xfff0) == 0 and base_hi == 0:
        return info
    if (pref_limit & 0xfff0) == 0 and limit_hi == 0:
        return info
    base = (base_hi << 32) | ((pref_base & 0xfff0) << 16)
    limit = (limit_hi << 32) | ((pref_limit & 0xfff0) << 16) | 0xfffff
    if limit >= base:
        info["prefetch_window"] = {"start": hex(base), "end": hex(limit)}
    return info


def _default_gpu_state():
    return {
        "boot_id": "",
        "last_attempt_epoch": 0.0,
        "last_success_epoch": 0.0,
        "fail_count": 0,
        "blocked": False,
        "blocked_reason": "",
        "last_bdf": "",
        "last_action": "",
    }


def _load_gpu_state_locked():
    global _GPU_STATE
    if _GPU_STATE is not None:
        return _GPU_STATE
    boot = _read_attr("/proc/sys/kernel/random/boot_id") or "unknown"
    st = _default_gpu_state()
    st["boot_id"] = boot
    raw = None
    try:
        with open(GPU_STATE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError, ValueError):
        raw = None
    if isinstance(raw, dict):
        old_boot = str(raw.get("boot_id") or "")
        if old_boot and old_boot != boot:
            # Host reboot: clear old failure/block state automatically.
            st = _default_gpu_state()
            st["boot_id"] = boot
            st["last_action"] = "boot_reset"
        else:
            st["boot_id"] = boot
            try:
                st["last_attempt_epoch"] = float(
                    raw.get("last_attempt_epoch", 0) or 0)
                st["last_success_epoch"] = float(
                    raw.get("last_success_epoch", 0) or 0)
            except (TypeError, ValueError):
                pass
            try:
                st["fail_count"] = max(0, int(raw.get("fail_count", 0) or 0))
            except (TypeError, ValueError):
                pass
            st["blocked"] = bool(raw.get("blocked", False))
            st["blocked_reason"] = str(raw.get("blocked_reason") or "")
            st["last_bdf"] = str(raw.get("last_bdf") or "")
            st["last_action"] = str(raw.get("last_action") or "")
    _GPU_STATE = st
    return st


def _write_gpu_state_locked(st):
    os.makedirs(GPU_STATE_DIR, exist_ok=True)
    tmp = f"{GPU_STATE_FILE}.tmp.{os.getpid()}.{threading.get_ident()}"
    data = json.dumps(st, indent=2, sort_keys=True).encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            view = view[n:]
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.replace(tmp, GPU_STATE_FILE)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(GPU_STATE_DIR,
                      os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _get_gpu_state():
    with _GPU_STATE_LOCK:
        return dict(_load_gpu_state_locked())


def _mutate_gpu_state(fn):
    """Apply fn to a copy of the cached state and only publish it after the
    new state has been durably written. A failed write must not leave the
    in-memory cache ahead of disk."""
    global _GPU_STATE
    with _GPU_STATE_LOCK:
        st = dict(_load_gpu_state_locked())
        fn(st)
        _write_gpu_state_locked(st)
        _GPU_STATE = st
        return dict(st)


def _probe_state_writable():
    try:
        os.makedirs(GPU_STATE_DIR, exist_ok=True)
        probe = os.path.join(
            GPU_STATE_DIR, f".probe-{os.getpid()}-{threading.get_ident()}")
        fd = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        os.unlink(probe)
        return True, None
    except OSError as e:
        return False, e


def _state_writable_now():
    return os.path.isdir(GPU_STATE_DIR) and os.access(GPU_STATE_DIR, os.W_OK)


def _runtime_snapshot():
    with _GPU_STATE_LOCK:
        return {
            "stuck": _GPU_STUCK,
            "stuck_since": _GPU_STUCK_SINCE,
            "started": _GPU_RESET_STARTED,
            "active_step": _GPU_ACTIVE_STEP,
            "steps": list(_GPU_STEPS or []),
            "mode": _GPU_MODE,
            "bdf": _GPU_ACTIVE_BDF,
        }


def _set_runtime_step(name):
    global _GPU_ACTIVE_STEP
    with _GPU_STATE_LOCK:
        _GPU_ACTIVE_STEP = name


def _state_start_attempt(mode, bdf):
    def mut(st):
        st["last_attempt_epoch"] = time.time()
        st["last_action"] = f"{mode}_in_progress"
        if bdf:
            st["last_bdf"] = bdf
    return _mutate_gpu_state(mut)


def _state_mark_success(mode, tier, bdf):
    def mut(st):
        if ((st.get("blocked") and st.get("blocked_reason") == "reset_stuck")
                or _GPU_STUCK or _gpu_cancelled()):
            st["last_action"] = "stuck"
            return
        now = time.time()
        st["last_attempt_epoch"] = now
        st["last_success_epoch"] = now
        st["fail_count"] = 0
        st["blocked"] = False
        st["blocked_reason"] = ""
        st["last_action"] = f"{mode}_ok:{tier}"
        if bdf:
            st["last_bdf"] = bdf
    return _mutate_gpu_state(mut)


def _state_mark_failure(mode, error, bdf=None, manual=False):
    reason = getattr(error, "reason", None) or str(error)

    def mut(st):
        st["last_attempt_epoch"] = time.time()
        if ((st.get("blocked") and st.get("blocked_reason") == "reset_stuck")
                or _GPU_STUCK or _gpu_cancelled()):
            st["last_action"] = "stuck"
            if bdf:
                st["last_bdf"] = bdf
            return
        st["fail_count"] = int(st.get("fail_count", 0)) + 1
        st["last_action"] = f"{mode}_failed"
        if bdf:
            st["last_bdf"] = bdf
        if manual or st["fail_count"] >= GPU_MAX_FAILURES:
            st["blocked"] = True
            if manual:
                st["blocked_reason"] = reason
            else:
                st["blocked_reason"] = (
                    f"{st['fail_count']} consecutive failures")
    return _mutate_gpu_state(mut)


def _state_mark_stuck():
    def mut(st):
        st["last_attempt_epoch"] = time.time()
        if not (st.get("blocked") and st.get("blocked_reason") == "reset_stuck"):
            st["fail_count"] = int(st.get("fail_count", 0)) + 1
        st["blocked"] = True
        st["blocked_reason"] = "reset_stuck"
        st["last_action"] = "stuck"
    return _mutate_gpu_state(mut)


def _gpu_status_dict():
    disc = _discover_gpu()
    state = _get_gpu_state()
    rt = _runtime_snapshot()
    now = time.time()
    mono = time.monotonic()
    rootdir = disc["rootdir"]
    root_present = disc["root_present"]
    gpu = disc["gpu"]
    bdf = disc["bdf"]
    pin = GPU_BDF or None
    pin_mismatch = bool(pin and (not gpu or bdf != pin))

    out = {
        "bdf": bdf,
        "configured_bdf": pin,
        "pin_mismatch": pin_mismatch,
        "root_port": GPU_ROOT_PORT,
        "root_port_present": root_present,
        "discovery_error": disc.get("discovery_error"),
        "discovered_by": "pci_id_under_root_port",
        "expected": f"{GPU_VENDOR}:{GPU_DEVICE}",
        "present": bool(gpu),
        "under_root_port": bool(gpu and _under_root_port(gpu["path"],
                                                         rootdir)),
        "bound": False,
        "driver": None,
        "config_readable": False,
        "identity_match": False,
        "vendor": gpu["vendor"] if gpu else None,
        "device": gpu["device"] if gpu else None,
        "power_state": gpu["power_state"] if gpu else None,
        "reset_in_progress": GPU_LOCK.locked(),
        "reset_stuck": bool(rt["stuck"] or
                            state.get("blocked_reason") == "reset_stuck"),
        "reset_step": rt["active_step"],
        "reset_mode": rt["mode"],
        "blocked": bool(state["blocked"]),
        "blocked_reason": state["blocked_reason"],
        "consecutive_failures": state["fail_count"],
        "max_failures": GPU_MAX_FAILURES,
        "last_action": state["last_action"],
        "last_bdf": state["last_bdf"],
        "state_writable": _state_writable_now(),
        "root_port_children": [
            {k: c.get(k) for k in
             ("bdf", "vendor", "device", "driver", "power_state")}
            for c in disc["children"]
        ],
        "outside_root_port_matches": [
            {k: c.get(k) for k in
             ("bdf", "vendor", "device", "driver", "power_state")}
            for c in disc["outside_matches"]
        ],
    }
    if rt["started"] is not None:
        out["reset_elapsed_s"] = round(mono - rt["started"], 1)
    if rt["stuck_since"] is not None:
        out["reset_stuck_s"] = round(mono - rt["stuck_since"], 1)
    last = float(state.get("last_attempt_epoch") or 0)
    if last > 0:
        out["last_reset_ago_s"] = round(max(0.0, now - last), 1)
        out["cooldown_remaining_s"] = round(
            max(0.0, GPU_RESET_COOLDOWN - max(0.0, now - last)), 1)
    else:
        out["cooldown_remaining_s"] = 0.0
    last_ok = float(state.get("last_success_epoch") or 0)
    if last_ok > 0:
        out["last_success_ago_s"] = round(max(0.0, now - last_ok), 1)

    root_info = _root_port_resource(rootdir) if root_present else {
        "prefetch_window": None, "link_speed": None, "link_width": None,
        "max_link_speed": None, "max_link_width": None}
    out["root_port_prefetch_window"] = root_info["prefetch_window"]
    out["root_port_link_speed"] = root_info["link_speed"]
    out["root_port_link_width"] = root_info["link_width"]
    out["root_port_max_link_speed"] = root_info["max_link_speed"]
    out["root_port_max_link_width"] = root_info["max_link_width"]
    out["root_port_other_drivers"] = (
        _root_port_blockers(rootdir, gpu["path"] if gpu else None)
        if root_present else [])

    out["sysfs_writable"] = {
        "unbind": _sysfs_writable(
            os.path.join(_drv_dir(), "unbind"))[0],
        "bind": _sysfs_writable(os.path.join(_drv_dir(), "bind"))[0],
        "reset_subordinate": _sysfs_writable(
            os.path.join(rootdir, "reset_subordinate"))[0],
        "remove": _sysfs_writable(os.path.join(rootdir, "remove"))[0],
        "reset": _sysfs_writable(os.path.join(rootdir, "reset"))[0],
        "rescan": _sysfs_writable(_rescan_path())[0],
    }

    bar2 = {"size_bytes": 0, "start": None, "end": None, "flags": None}
    rebar = None
    cards, renders = [], []
    dev_nodes = {}
    if gpu:
        devdir = gpu["path"]
        out["driver"] = gpu["driver"]
        out["bound"] = bool(gpu["driver"])
        out["config_readable"] = _config_identity_ok(devdir)
        out["identity_match"] = out["config_readable"]
        out["under_root_port"] = _under_root_port(devdir, rootdir)
        out["endpoint_link_speed"] = _read_attr(
            os.path.join(devdir, "current_link_speed"))
        out["endpoint_link_width"] = _read_attr(
            os.path.join(devdir, "current_link_width"))
        out["endpoint_max_link_speed"] = _read_attr(
            os.path.join(devdir, "max_link_speed"))
        out["endpoint_max_link_width"] = _read_attr(
            os.path.join(devdir, "max_link_width"))
        rm = _read_attr(os.path.join(devdir, "reset_method"))
        out["reset_method"] = rm.split() if rm else []
        out["drm_nodes"] = _drm_nodes(devdir)
        bar2 = _bar2_resource(devdir)
        rebar = _rebar_info(devdir)
        cards, renders = _drm_class_info(devdir)
        for r in renders:
            dev_nodes[r["name"]] = _dev_node_info(r["name"])
        out["config_writable"] = _sysfs_writable(
            _config_path(devdir))[0]
    else:
        out["endpoint_link_speed"] = None
        out["endpoint_link_width"] = None
        out["endpoint_max_link_speed"] = None
        out["endpoint_max_link_width"] = None
        out["reset_method"] = []
        out["drm_nodes"] = []
        out["config_writable"] = False

    out["bar2_size_bytes"] = bar2["size_bytes"]
    out["bar2_size_human"] = _fmt_bytes(bar2["size_bytes"])
    out["bar2_start"] = hex(bar2["start"]) if bar2["start"] is not None else None
    out["bar2_end"] = hex(bar2["end"]) if bar2["end"] is not None else None
    out["bar2_flags"] = hex(bar2["flags"]) if bar2["flags"] is not None else None
    out["bar2_ok"] = bar2["size_bytes"] >= EXPECTED_BAR2_BYTES
    if rebar:
        out["rebar_cap_offset"] = hex(rebar["cap_offset"])
        out["rebar_ctrl_offset"] = hex(rebar["ctrl_offset"])
        out["rebar_cap_raw"] = hex(rebar["cap_raw"])
        out["rebar_supported_mask"] = hex(rebar["supported_mask"])
        out["rebar_supported_16g"] = rebar["supported_16g"]
        out["rebar_ctrl"] = f"0x{rebar['ctrl']:08x}"
        out["rebar_bar_index"] = rebar["bar_index"]
        out["rebar_size_index"] = rebar["size_index"]
        out["rebar_size_bytes"] = rebar["size_bytes"]
        out["rebar_size_human"] = _fmt_bytes(rebar["size_bytes"])
        out["rebar_info_present"] = True
    else:
        out["rebar_cap_offset"] = None
        out["rebar_ctrl_offset"] = None
        out["rebar_cap_raw"] = None
        out["rebar_supported_mask"] = None
        out["rebar_supported_16g"] = False
        out["rebar_ctrl"] = None
        out["rebar_bar_index"] = None
        out["rebar_size_index"] = None
        out["rebar_size_bytes"] = 0
        out["rebar_size_human"] = None
        out["rebar_info_present"] = False
    out["rebar_writable"] = bool(
        out.get("config_writable") and rebar and rebar["supported_16g"])
    out["drm_sysfs_cards"] = [c["name"] for c in cards]
    out["drm_sysfs_renders"] = [r["name"] for r in renders]
    out["drm_dev_nodes"] = dev_nodes
    warnings = []
    if pin_mismatch:
        # A pin is a preflight guard; a successful re-enumeration may move
        # the BDF, so do not make post-recovery health fail on the old pin.
        warnings.append("configured_bdf_mismatch")
    for name, info in dev_nodes.items():
        if name.startswith("render") and not info.get("char_device"):
            warnings.append(f"missing_dev_node:{info.get('path')}")
    out["warnings"] = warnings
    out["issues"] = _gpu_issues_from_status(out)
    out["health"] = "healthy" if not out["issues"] else "degraded"
    return out


def _gpu_issues_from_status(st):
    issues = []
    if st.get("discovery_error"):
        issues.append("discovery_error")
    if not st.get("root_port_present"):
        issues.append("root_port_missing")
    if not st.get("present"):
        issues.append("gpu_missing_under_root_port")
    else:
        if not st.get("config_readable"):
            issues.append("config_unreadable")
        if st.get("driver") != "xe":
            issues.append(f"driver_{st.get('driver') or 'none'}")
        if st.get("power_state") == "D3cold":
            issues.append("power_D3cold")
        if not st.get("bar2_ok"):
            issues.append(f"small_bar2:{st.get('bar2_size_human')}")
        if not st.get("rebar_info_present"):
            issues.append("rebar_capability_missing")
        elif not st.get("rebar_supported_16g"):
            issues.append("rebar_16g_unsupported")
        elif st.get("rebar_size_index") != REBAR_BAR2_SIZE_INDEX:
            issues.append(f"rebar_size_index:{st.get('rebar_size_index')}")
        if st.get("bound") and not st.get("drm_sysfs_renders"):
            issues.append("missing_render_sysfs_node")
    # Container /dev/dri visibility (drm_dev_nodes) is diagnostic only:
    # a stale dev mount must not make the sidecar escalate real PCI recovery.
    if st.get("outside_root_port_matches"):
        issues.append("gpu_outside_root_port")
    for blocker in st.get("root_port_other_drivers") or []:
        if blocker == "discovery_error":
            issues.append("root_port_discovery_error")
        else:
            issues.append(f"sibling_driver:{blocker}")
    return issues


def gpu_status():
    if not BDF_RE.match(GPU_ROOT_PORT):
        raise ValueError("invalid GPU_ROOT_PORT")
    if GPU_BDF and not BDF_RE.match(GPU_BDF):
        raise ValueError("invalid GPU_BDF")
    return _gpu_status_dict()


def _healthy_now():
    st = _gpu_status_dict()
    return (not st["issues"]), st["issues"], st


def _wait_healthy(timeout):
    deadline = time.monotonic() + max(0.0, float(timeout))
    last = None
    while True:
        _check_cancelled()
        ok, issues, st = _healthy_now()
        if ok:
            return {"bdf": st["bdf"], "bar2": st["bar2_size_human"]}
        last = issues
        if time.monotonic() >= deadline:
            raise GpuError(
                f"GPU did not verify healthy: {', '.join(last or ['unknown'])}")
        time.sleep(0.25)


def _state_writable_preflight():
    ok, err = _probe_state_writable()
    if not ok:
        raise GpuRefused(
            f"refusing recovery: GPU state directory {GPU_STATE_DIR} is not "
            f"writable ({err}); mount a writable state volume",
            code="config_error")


def _preflight_common(discovery, mode):
    err = _gpu_config_error()
    if err:
        raise GpuConfigError(err)
    _state_writable_preflight()
    if discovery.get("discovery_error"):
        raise GpuRefused(
            f"refusing {mode}: PCI device discovery failed: "
            f"{discovery['discovery_error']}", code="config_error")
    outside = discovery.get("outside_matches") or []
    if outside:
        found = ", ".join(m["bdf"] for m in outside)
        raise GpuRefused(
            f"refusing {mode}: {GPU_VENDOR}:{GPU_DEVICE} found outside the "
            f"dedicated root port {GPU_ROOT_PORT} at {found}; remove/repair "
            "the stray device before recovery", code="identity_mismatch")
    matches = discovery["matches"]
    pin = GPU_BDF or None
    if pin:
        if len(matches) != 1 or matches[0]["bdf"] != pin:
            found = ", ".join(m["bdf"] for m in matches) or "none"
            raise GpuRefused(
                f"refusing {mode}: configured GPU_BDF pin {pin} does not "
                f"match live discovery under {GPU_ROOT_PORT} (found {found})",
                code="identity_mismatch")
    if len(matches) > 1:
        raise GpuRefused(
            "refusing recovery: multiple 8086:e20b devices under root port: " +
            ", ".join(m["bdf"] for m in matches),
            code="identity_mismatch")
    rootdir = discovery["rootdir"]
    gpu = discovery["gpu"]
    gpu_config_ok = bool(gpu and _config_identity_ok(gpu["path"]))
    if mode == "quick":
        if not discovery["root_present"]:
            raise GpuRefused(f"missing {rootdir}", code="config_error")
        if not gpu:
            raise GpuRefused(
                f"missing readable B580 {GPU_VENDOR}:{GPU_DEVICE} under "
                f"root port {GPU_ROOT_PORT}", code="config_error")
        if not gpu_config_ok:
            raise GpuRefused(
                "refusing quick reset: PCI config space is unreadable or "
                "does not match the expected identity; use POST /gpu/recover",
                code="config_error")
        blockers = _root_port_blockers(rootdir, gpu["path"])
    elif mode == "recover":
        blockers = (_root_port_blockers(rootdir, gpu["path"] if gpu else None)
                    if discovery["root_present"] else [])
    else:
        raise ValueError(f"unknown GPU mode {mode}")
    if blockers == ["discovery_error"]:
        raise GpuRefused(
            "refusing recovery: PCI device discovery failed while "
            "checking drivers below the root port", code="config_error")
    if blockers:
        raise GpuRefused(
            "refusing recovery: drivers bound below root port: " +
            ", ".join(blockers), code="sibling_driver")
    if gpu and gpu.get("driver") not in (None, "xe"):
        raise GpuRefused(
            f"refusing recovery: B580 {gpu['bdf']} is bound to "
            f"{gpu['driver']}, not xe", code="sibling_driver")
    if mode == "recover" and gpu_config_ok:
        info_rebar = _rebar_info(gpu["path"])
        if (not info_rebar or
                info_rebar.get("bar_index") != REBAR_BAR2_INDEX or
                not info_rebar.get("supported_16g")):
            raise GpuRefused(
                "refusing recovery: B580 ReBAR capability for BAR2 with "
                "16GiB support was not found in PCI config space",
                code="config_error")
    if not os.path.isdir(_drv_dir()):
        raise GpuRefused(
            f"missing xe driver directory {_drv_dir()}",
            code="config_error")
    required = [
        ("xe unbind", os.path.join(_drv_dir(), "unbind")),
        ("xe bind", os.path.join(_drv_dir(), "bind")),
    ]
    if discovery["root_present"]:
        required.append((
            "root-port reset_subordinate",
            os.path.join(rootdir, "reset_subordinate")))
    if mode == "recover":
        required.append(("PCI bus rescan", _rescan_path()))
        if discovery["root_present"]:
            required.extend([
                ("root-port remove", os.path.join(rootdir, "remove")),
                ("root-port reset", os.path.join(rootdir, "reset")),
            ])
        if gpu_config_ok:
            required.append(("GPU PCI config",
                             _config_path(gpu["path"])))
    seen = set()
    for label, path in required:
        if path in seen:
            continue
        seen.add(path)
        if not os.path.exists(path):
            raise GpuRefused(f"missing {label} {path}", code="config_error")
        ok, err = _sysfs_writable(path)
        if not ok:
            raise GpuRefused(
                f"refusing recovery: {label} {path} is not writable "
                f"in the container: {err}", code="config_error")
    if mode == "quick":
        st = _gpu_status_dict()
        if not st.get("bar2_ok"):
            raise GpuRefused(
                "refusing quick reset: BAR2 is "
                f"{st.get('bar2_size_human')}, needs 16GiB; use "
                "POST /gpu/recover", code="small_bar")
        if not st.get("rebar_info_present") or not st.get("rebar_supported_16g"):
            raise GpuRefused(
                "refusing quick reset: ReBAR 16GiB capability not confirmed",
                code="config_error")
    return {"rootdir": rootdir, "gpu": gpu, "drvdir": _drv_dir()}


def _bind_with_retry(drvdir, devdir, timeout):
    bdf = os.path.basename(os.path.normpath(devdir))
    deadline = time.monotonic() + max(0.0, float(timeout))
    last = None
    while True:
        _check_cancelled()
        if os.path.islink(os.path.join(devdir, "driver")):
            drv = os.path.basename(os.readlink(os.path.join(devdir, "driver")))
            if drv == "xe":
                return "already bound"
            raise GpuError(f"device bound to {drv}, not xe")
        try:
            _write_sysfs(os.path.join(drvdir, "bind"), bdf + "\n")
            return "bound"
        except OSError as e:
            last = e
        if time.monotonic() >= deadline:
            raise GpuError(f"bind failed: {last}")
        time.sleep(0.25)


def _unbind_device_if_needed(discovery, devdir, steps, step):
    """Unbind xe from the target GPU if bound. Adds steps with the same names
    as the original quick-reset contract when called for the primary GPU."""
    driver = _read_driver_name(devdir)
    if not driver:
        steps.append({"step": "unbind", "ok": True, "ms": 0,
                      "detail": "already unbound"})
        return False
    if driver != "xe":
        raise GpuRefused(
            f"refusing reset: {devdir} is bound to {driver}, not xe",
            code="sibling_driver", steps=steps)
    unbind_file = os.path.join(_drv_dir(), "unbind")
    bdf = os.path.basename(os.path.normpath(devdir))
    step("unbind", lambda: _write_sysfs(unbind_file, bdf + "\n"))
    step("wait_unbind", lambda: _wait_until(
        lambda: not os.path.islink(os.path.join(devdir, "driver")),
        5.0, "unbind"))
    return True


def _rollback_bind(devdir, drvdir, steps):
    driver = os.path.join(devdir, "driver")

    def bound_to_xe():
        try:
            return os.path.basename(os.readlink(driver)) == "xe"
        except OSError:
            return False

    t0 = time.monotonic()
    if bound_to_xe():
        steps.append({"step": "rollback_bind", "ok": True, "ms": 0,
                      "detail": "already bound to xe"})
        return
    if os.path.islink(driver):
        try:
            other = os.path.basename(os.readlink(driver))
        except OSError:
            other = "unknown"
        steps.append({"step": "rollback_bind", "ok": False, "ms": 0,
                      "error": f"driver link points to {other}, not xe"})
        return
    try:
        detail = _bind_with_retry(drvdir, devdir, 5.0)
        remaining = max(0.05, 5.0 - (time.monotonic() - t0))
        _wait_until(bound_to_xe, remaining, "xe rollback bind")
        steps.append({"step": "rollback_bind", "ok": True,
                      "ms": round((time.monotonic() - t0) * 1000),
                      "detail": detail})
    except Exception as re:
        steps.append({"step": "rollback_bind", "ok": False,
                      "error": str(re),
                      "ms": round((time.monotonic() - t0) * 1000)})


def _run_quick_tier(discovery, info, steps, step,
                    rollback_on_failure=True, raise_on_failure=True):
    """Tier 1: unbind xe -> reset_subordinate at dedicated root port -> bind."""
    rootdir = info["rootdir"]
    drvdir = info["drvdir"]
    gpu = discovery["gpu"]
    if not gpu:
        raise GpuError("GPU disappeared before quick reset", steps=steps)
    devdir = gpu["path"]
    unbound_by_us = False
    reset_attempted = False

    def do_reset():
        nonlocal reset_attempted
        reset_attempted = True
        return _write_sysfs(os.path.join(rootdir, "reset_subordinate"),
                            "1\n")

    try:
        unbound_by_us = _unbind_device_if_needed(
            discovery, devdir, steps, step)
        if os.path.islink(os.path.join(devdir, "driver")):
            raise GpuError(
                "xe driver reappeared before reset_subordinate; aborting",
                steps=steps)
        step("reset_subordinate", do_reset)
        step("settle", lambda: time.sleep(GPU_RESET_SETTLE))
        step("bind", lambda: _bind_with_retry(drvdir, devdir,
                                              GPU_BIND_TIMEOUT))
        step("wait_bind", lambda: _wait_until(
            lambda: _read_driver_name(devdir) == "xe",
            GPU_BIND_TIMEOUT, "xe driver bind"))
        step("wait_drm", lambda: _wait_until(
            lambda: bool(_drm_nodes(devdir) or _drm_class_info(devdir)[1]),
            GPU_DRM_TIMEOUT, "DRM nodes"))
        step("verify", lambda: _wait_healthy(GPU_VERIFY_TIMEOUT))
        return True
    except Exception as e:
        rt = _runtime_snapshot()
        cancelled = bool(rt["stuck"] or _gpu_cancelled())
        # Once reset_subordinate has been written (even if the write raised,
        # e.g. -ETIME), the device may be mid-reset/wedged: do not blindly
        # rebind xe onto a half-reset device.
        if (rollback_on_failure and unbound_by_us and not reset_attempted
                and not cancelled):
            _rollback_bind(devdir, drvdir, steps)
        if isinstance(e, GpuStuck):
            if not e.steps:
                e.steps = steps
            raise
        if isinstance(e, (GpuRefused, GpuManualRequired)):
            if not e.steps:
                e.steps = steps
            raise
        if raise_on_failure:
            if isinstance(e, GpuError):
                if not e.steps:
                    e.steps = steps
                raise
            raise GpuError(f"GPU reset failed: {e}", steps=steps)
        return False


def _restore_rebar_16g(devdir):
    info = _rebar_info(devdir)
    if not info:
        raise GpuError("ReBAR extended capability for BAR2 not found")
    if info["bar_index"] != REBAR_BAR2_INDEX:
        raise GpuError(
            f"unexpected ReBAR BAR index {info['bar_index']}, expected 2")
    if not info["supported_16g"]:
        raise GpuError(
            "hardware ReBAR capability does not advertise 16GiB "
            f"(supported mask {info['supported_mask']:#x})")
    before = info["ctrl"]
    target = (before & ~0x1f00) | (REBAR_BAR2_SIZE_INDEX << 8)
    size_changed = info["size_index"] != REBAR_BAR2_SIZE_INDEX
    old_cmd = _pci_read_word(devdir, 0x04)
    new_cmd = old_cmd & ~0x0002       # clear Memory Space Enable
    ctrl_offset = info["ctrl_offset"]
    cmd_changed = new_cmd != old_cmd
    if not size_changed and not cmd_changed:
        return {"changed": False, "ctrl_before": f"0x{before:08x}",
                "ctrl_after": f"0x{before:08x}"}
    _pci_write(devdir, 0x04, new_cmd.to_bytes(2, "little"))
    try:
        if size_changed:
            _pci_write(devdir, ctrl_offset, target.to_bytes(4, "little"))
            after = _pci_read_dword(devdir, ctrl_offset)
            if after != target:
                raise GpuError(
                    f"ReBAR control readback mismatch: {after:#010x} != "
                    f"{target:#010x}")
        else:
            after = before
    except Exception:
        # Restore independently: a failure restoring one register must not
        # skip restoring the other before propagating the error.
        try:
            if size_changed:
                _pci_write(devdir, ctrl_offset, before.to_bytes(4, "little"))
        except OSError:
            pass
        try:
            _pci_write(devdir, 0x04, old_cmd.to_bytes(2, "little"))
        except OSError:
            pass
        raise
    return {"changed": True, "ctrl_changed": size_changed,
            "ctrl_before": f"0x{before:08x}",
            "ctrl_after": f"0x{after:08x}",
            "ctrl_offset": ctrl_offset,
            "command_before": f"0x{old_cmd:04x}",
            "command_after": f"0x{new_cmd:04x}"}


def _rollback_rebar_write(devdir, detail):
    """Best-effort restore of ReBAR control and command register if the
    subsequent root-port remove fails before the device is removed. Also runs
    when cancellation interrupts the gap between restore and remove: the
    device is still present and must not be left with memory decode disabled."""
    if not detail or not detail.get("changed"):
        return
    try:
        if detail.get("ctrl_changed") and detail.get("ctrl_offset") is not None:
            _pci_write(devdir, detail["ctrl_offset"],
                       int(detail["ctrl_before"], 16).to_bytes(4, "little"))
    except (OSError, KeyError, ValueError):
        pass
    try:
        _pci_write(devdir, 0x04,
                   int(detail["command_before"], 16).to_bytes(2, "little"))
    except (OSError, KeyError, ValueError):
        pass


def _unbind_all_below_root(discovery, steps, step):
    """Unbind non-pcieport drivers below root port for recovery.

    Only the discovered B580 bound to xe (or an unreadable target's xe
    binding) may be unbound. Any other driver is an unexpected sibling: fail
    closed before writing anything, including siblings that appeared after
    preflight or a power-tier re-enumeration."""
    if discovery.get("discovery_error"):
        raise GpuRefused(
            f"refusing recovery: PCI device discovery failed: "
            f"{discovery['discovery_error']}", code="discovery_error",
            steps=steps)
    rootdir = discovery["rootdir"]
    if not discovery["root_present"]:
        return
    gpu = discovery.get("gpu")
    target_real = (os.path.realpath(gpu["path"])
                   if gpu and gpu.get("path") else None)
    candidates = []
    for child in discovery["children"]:
        path = child["path"]
        driver = _read_driver_name(path)
        if not driver or driver == "pcieport":
            continue
        real = os.path.realpath(path)
        bdf = child["bdf"]
        if driver == "xe" and (target_real is None or real == target_real):
            candidates.append((bdf, path, "xe"))
            continue
        raise GpuRefused(
            f"refusing recovery: unexpected driver {driver} on "
            f"{bdf} below root port {GPU_ROOT_PORT}",
            code="sibling_driver")
    for bdf, path, driver in candidates:
        drvdir = _sysfs("bus/pci/drivers", driver)
        step(f"unbind:{bdf}:{driver}", lambda p=os.path.join(drvdir, "unbind"),
             b=bdf: _write_sysfs(p, b + "\n"))
        step(f"wait_unbind:{bdf}", lambda d=path: _wait_until(
            lambda: not os.path.islink(os.path.join(d, "driver")),
            5.0, f"unbind {bdf}"))


def _wait_root(timeout):
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        _check_cancelled()
        disc = _discover_gpu()
        if disc["root_present"]:
            return {"root_port": GPU_ROOT_PORT}
        if time.monotonic() >= deadline:
            raise GpuManualRequired(
                f"root port {GPU_ROOT_PORT} did not reappear after rescan",
                reason="root_port_not_found")
        time.sleep(0.25)


def _wait_gpu_readable(timeout, allow_root_missing_retry=False,
                       ignore_cancel=False):
    deadline = time.monotonic() + max(0.0, float(timeout))
    extra_rescan = False
    while True:
        if not ignore_cancel:
            _check_cancelled()
        disc = _discover_gpu()
        if _gpu_accessible(disc):
            return {"bdf": disc["bdf"],
                    "root_port": GPU_ROOT_PORT}
        if time.monotonic() >= deadline:
            if (allow_root_missing_retry and not disc["root_present"]
                    and not extra_rescan):
                extra_rescan = True
                try:
                    _write_sysfs(_rescan_path(), "1\n")
                except OSError:
                    pass
                deadline = time.monotonic() + max(0.0, float(timeout))
                continue
            if not disc["root_present"]:
                raise GpuManualRequired(
                    f"root port {GPU_ROOT_PORT} did not return after rescan",
                    reason="root_port_not_found")
            raise GpuManualRequired(
                f"B580 {GPU_VENDOR}:{GPU_DEVICE} is not readable under root "
                f"port {GPU_ROOT_PORT} after rescan",
                reason="gpu_unreadable")
        time.sleep(0.25)


def _late_unbind_all_below_root(discovery, steps, step):
    """Re-validate/unbind below the root port after hardware has already been
    touched. A topology/sibling refusal at this point is no longer a clean
    preflight 412: leave the device for operator/manual recovery."""
    try:
        _unbind_all_below_root(discovery, steps, step)
    except GpuRefused as e:
        raise GpuManualRequired(str(e), reason=e.code or "sibling_driver",
                                steps=e.steps or steps)


def _discovery_or_manual(disc):
    if disc.get("discovery_error"):
        raise GpuManualRequired(
            f"PCI device discovery failed during recovery: "
            f"{disc['discovery_error']}", reason="discovery_error")
    return disc


def _tier_power_recovery(discovery, steps, step):
    """Tier 3: root-port PM reset; if still unreadable remove dedicated root
    port + global rescan. Never loops unbounded."""
    disc = _discovery_or_manual(discovery)
    if not disc["root_present"]:
        step("rescan_root_bus", lambda: _write_sysfs(_rescan_path(), "1\n"))
        step("wait_root_port", lambda: _wait_root(GPU_RESCAN_TIMEOUT))
        disc = _discovery_or_manual(_discover_gpu())
    if disc["root_present"] and not _gpu_accessible(disc):
        _late_unbind_all_below_root(disc, steps, step)
        try:
            step("root_port_pm_reset", lambda: _write_sysfs(
                os.path.join(disc["rootdir"], "reset"), "1\n"))
            step("settle_pm_reset", lambda: time.sleep(GPU_PM_RESET_SETTLE))
        except GpuError:
            # A failed PM-reset write must not abort recovery: rediscover and
            # fall through to the root-port remove/rescan path if still
            # unreadable.
            pass
        disc = _discovery_or_manual(_discover_gpu())
        if _gpu_accessible(disc):
            return disc
        if disc["root_present"]:
            # PM reset may have re-probed drivers: re-validate/unbind before
            # writing root-port remove.
            _late_unbind_all_below_root(disc, steps, step)
            _check_cancelled()
            step("remove_root_port_power", lambda: _write_sysfs(
                os.path.join(disc["rootdir"], "remove"), "1\n"),
                check_cancel=False)
            # remove -> rescan is one critical section: once remove succeeded,
            # do not let a timeout/cancel skip the rescan and leave the root
            # port absent from the bus.
            step("settle_remove_power", lambda: time.sleep(GPU_REMOVE_SETTLE),
                 check_cancel=False)
        try:
            step("rescan_after_power", lambda: _write_sysfs(
                _rescan_path(), "1\n"), check_cancel=False)
        except GpuError as e:
            removed_power = any(
                x.get("step") == "remove_root_port_power" and x.get("ok")
                for x in steps)
            if removed_power:
                raise GpuError(
                    f"root port {GPU_ROOT_PORT} was removed but PCI rescan "
                    f"failed: {e}. {PENDING_RESCAN_GUIDANCE}",
                    steps=e.steps or steps, pending_rescan=True)
            raise
        step("settle_rescan_power", lambda: time.sleep(GPU_RESCAN_SETTLE),
             check_cancel=False)
        step("wait_reenumerate_power", lambda: _wait_gpu_readable(
            GPU_RESCAN_TIMEOUT, allow_root_missing_retry=True,
            ignore_cancel=True), check_cancel=False)
        disc = _discovery_or_manual(_discover_gpu())
    if not disc["root_present"]:
        raise GpuManualRequired(
            f"root port {GPU_ROOT_PORT} did not return after rescan",
            reason="root_port_not_found")
    if not _gpu_accessible(disc):
        raise GpuManualRequired(
            f"B580 {GPU_VENDOR}:{GPU_DEVICE} is not readable under root "
            f"port {GPU_ROOT_PORT} after recovery",
            reason="gpu_unreadable")
    return disc


def _require_rebar_write_access(gpu):
    """After the power tier the GPU may have re-enumerated at a new address;
    re-check that its PCI config file is present/writable before unbinding."""
    rinfo = _rebar_info(gpu["path"])
    if (not rinfo or rinfo.get("bar_index") != REBAR_BAR2_INDEX or
            not rinfo.get("supported_16g")):
        raise GpuManualRequired(
            "B580 ReBAR BAR2 capability with 16GiB support is unavailable; "
            "cannot perform live re-enumeration", reason="rebar_16g_unsupported")
    cfg = _config_path(gpu["path"])
    if not os.path.exists(cfg):
        raise GpuManualRequired(
            f"GPU PCI config {cfg} is missing after power recovery",
            reason="config_error")
    ok, err = _sysfs_writable(cfg)
    if not ok:
        raise GpuManualRequired(
            f"GPU PCI config {cfg} is not writable after power recovery: "
            f"{err}", reason="config_error")


def _recover_blockers(gpu):
    """Late sibling/topology check for a recover path; refusals after
    preflight/hardware become 503 manual_required."""
    blockers = _root_port_blockers(_root_dir(), gpu["path"])
    if blockers:
        if blockers == ["discovery_error"]:
            raise GpuManualRequired(
                "PCI device discovery failed during recovery",
                reason="discovery_error")
        raise GpuManualRequired(
            "drivers bound below root port during recovery: " +
            ", ".join(blockers), reason="sibling_driver")
    if gpu.get("driver") not in (None, "xe"):
        raise GpuManualRequired(
            f"B580 {gpu['bdf']} is bound to {gpu.get('driver')}, not xe",
            reason="sibling_driver")


def _post_rescan_manual(reason, fn):
    """A bind/DRM wait failure after the root port was already removed and
    rescanned is manual-required (503), not a generic 500 reset failure."""
    try:
        return fn()
    except (GpuStuck, GpuManualRequired):
        raise
    except Exception as e:
        raise GpuManualRequired(str(e), reason=reason)


def _run_recover_tier(steps, step):
    disc = _discovery_or_manual(_discover_gpu())
    did_power = False
    if not _gpu_accessible(disc):
        disc = _tier_power_recovery(disc, steps, step)
        did_power = True
    if not disc["gpu"]:
        raise GpuManualRequired(
            f"B580 {GPU_VENDOR}:{GPU_DEVICE} is not readable under root "
            f"port {GPU_ROOT_PORT}", reason="gpu_unreadable")

    # Only skip the standard reset if a power/rescan tier just restored a
    # structurally healthy GPU. A sysfs-healthy card can still be wedged in xe
    # (the sidecar has no kernel-log signal), so an initial healthy status
    # still gets the caller-requested Tier 1 reset.
    if did_power:
        ok, _issues, _st = _healthy_now()
        if ok:
            return "power_recovery"

    gpu = disc["gpu"]
    _recover_blockers(gpu)
    bar2 = _bar2_resource(gpu["path"])
    if bar2["size_bytes"] >= EXPECTED_BAR2_BYTES and gpu["driver"] == "xe":
        try:
            ok = _run_quick_tier(
                disc, {"rootdir": disc["rootdir"], "drvdir": _drv_dir(),
                       "gpu": gpu}, steps, step,
                rollback_on_failure=False, raise_on_failure=False)
        except GpuRefused as e:
            raise GpuManualRequired(
                str(e), reason=e.code or "manual_required",
                steps=e.steps or steps)
        reset_completed = any(
            s.get("step") == "reset_subordinate" and s.get("ok")
            for s in steps)
        if ok:
            return "quick_reset"
        disc = _discovery_or_manual(_discover_gpu())
        power_fallback = False
        if not _gpu_accessible(disc):
            disc = _tier_power_recovery(disc, steps, step)
            power_fallback = True
        if power_fallback:
            ok, _issues, _st = _healthy_now()
            if ok:
                return "power_recovery"
        ok, _issues, _st = _healthy_now()
        if ok:
            if reset_completed:
                return "quick_reset"
            # Tier 1 failed before reset_subordinate was written; a still
            # structurally healthy card is not proof the requested reset
            # happened. Never report false 200 success.
            raise GpuError(
                "quick reset tier failed before reset_subordinate completed; "
                "not reporting success", steps=steps)
        gpu = disc["gpu"]
    elif bar2["size_bytes"] >= EXPECTED_BAR2_BYTES and not gpu["driver"]:
        try:
            step("bind_existing", lambda: _bind_with_retry(
                _drv_dir(), gpu["path"], GPU_BIND_TIMEOUT))
            step("wait_bind_existing", lambda: _wait_until(
                lambda: _read_driver_name(gpu["path"]) == "xe",
                GPU_BIND_TIMEOUT, "xe driver bind"))
            step("wait_drm_existing", lambda: _wait_until(
                lambda: bool(_drm_nodes(gpu["path"]) or
                             _drm_class_info(gpu["path"])[1]),
                GPU_DRM_TIMEOUT, "DRM nodes"))
            step("verify_existing", lambda: _wait_healthy(GPU_VERIFY_TIMEOUT))
            return "bind_existing"
        except (GpuManualRequired, GpuRefused, GpuStuck):
            raise
        except Exception:
            disc = _discovery_or_manual(_discover_gpu())
            power_fallback = False
            if not _gpu_accessible(disc):
                disc = _tier_power_recovery(disc, steps, step)
                power_fallback = True
            if power_fallback:
                ok, _issues, _st = _healthy_now()
                if ok:
                    return "power_recovery"
            ok, _issues, _st = _healthy_now()
            if ok:
                return "bind_existing"
            gpu = disc["gpu"]

    if not gpu:
        raise GpuManualRequired(
            f"B580 {GPU_VENDOR}:{GPU_DEVICE} is not readable under root "
            f"port {GPU_ROOT_PORT}", reason="gpu_unreadable")

    # Live re-enumeration with 16GiB ReBAR. Re-validate capability and
    # config writability after any earlier tier before unbinding so a
    # re-enumerated/missing device does not get left unbound.
    _require_rebar_write_access(gpu)
    _late_unbind_all_below_root(disc, steps, step)
    rebar_box = {}
    remove_box = {}

    def do_restore_rebar():
        detail = _restore_rebar_16g(gpu["path"])
        rebar_box["detail"] = detail
        return detail

    def do_remove_root_port():
        _write_sysfs(os.path.join(disc["rootdir"], "remove"), "1\n")
        remove_box["done"] = True

    try:
        step("restore_rebar", do_restore_rebar)
        _check_cancelled()
        # Check cancellation before starting removal, but not after: once the
        # remove write succeeds, the rescan below is a critical section and
        # must run even if the request timeout just fired.
        step("remove_root_port", do_remove_root_port, check_cancel=False)
    except BaseException:
        if not remove_box.get("done"):
            _rollback_rebar_write(gpu["path"], rebar_box.get("detail"))
        raise
    step("settle_remove", lambda: time.sleep(GPU_REMOVE_SETTLE),
         check_cancel=False)
    try:
        step("rescan", lambda: _write_sysfs(_rescan_path(), "1\n"),
             check_cancel=False)
    except GpuError as e:
        if remove_box.get("done"):
            raise GpuError(
                f"root port {GPU_ROOT_PORT} was removed but PCI rescan "
                f"failed: {e}. {PENDING_RESCAN_GUIDANCE}",
                steps=e.steps or steps, pending_rescan=True)
        raise
    step("settle_rescan", lambda: time.sleep(GPU_RESCAN_SETTLE),
         check_cancel=False)
    step("wait_reenumerate", lambda: _wait_gpu_readable(
        GPU_RESCAN_TIMEOUT, allow_root_missing_retry=True,
        ignore_cancel=True), check_cancel=False)
    disc = _discovery_or_manual(_discover_gpu())
    if not disc["root_present"] or not disc["gpu"]:
        raise GpuManualRequired(
            f"B580 {GPU_VENDOR}:{GPU_DEVICE} was not re-enumerated under "
            f"root port {GPU_ROOT_PORT}", reason="gpu_unreadable")
    new_gpu = disc["gpu"]
    _recover_blockers(new_gpu)
    if new_gpu.get("driver") not in (None, "xe"):
        raise GpuManualRequired(
            f"B580 re-enumerated bound to {new_gpu.get('driver')}, not xe",
            reason="sibling_driver")
    if new_gpu["driver"] != "xe":
        step("bind_after_rescan", lambda: _post_rescan_manual(
            "bind_after_rescan_failed",
            lambda: _bind_with_retry(
                _drv_dir(), new_gpu["path"], GPU_BIND_TIMEOUT)))
        step("wait_bind_after_rescan", lambda: _post_rescan_manual(
            "bind_after_rescan_failed",
            lambda: _wait_until(
                lambda: _read_driver_name(new_gpu["path"]) == "xe",
                GPU_BIND_TIMEOUT, "xe driver bind")))
    step("wait_drm_after_rescan", lambda: _post_rescan_manual(
        "drm_after_rescan_failed",
        lambda: _wait_until(
            lambda: bool(_drm_nodes(new_gpu["path"]) or
                         _drm_class_info(new_gpu["path"])[1]),
            GPU_DRM_TIMEOUT, "DRM nodes")))

    def verify_after_rescan():
        try:
            return _wait_healthy(GPU_VERIFY_TIMEOUT)
        except GpuStuck:
            raise
        except GpuError as e:
            reason = ("rebar_not_restored"
                      if "small_bar2" in str(e) or "rebar" in str(e)
                      else "verify_after_rescan_failed")
            raise GpuManualRequired(
                f"GPU did not verify healthy after re-enumeration: {e}",
                reason=reason)

    step("verify_after_rescan", verify_after_rescan)
    return "rebar_reenumerate"


def _gpu_action(mode="quick", cancel=None):
    """Run quick (Tier 1) or recover (tiered live) B580 recovery. No request
    input reaches a path or command; target is discovered by PCI ID under the
    fixed dedicated root port."""
    global _GPU_RESET_STARTED, _GPU_ACTIVE_STEP, _GPU_STEPS, _GPU_MODE
    global _GPU_CANCEL, _GPU_ACTIVE_BDF
    if mode not in ("quick", "recover"):
        raise ValueError(f"unknown GPU recovery mode {mode}")
    if cancel is None:
        cancel = threading.Event()
    action_name = "gpu_reset" if mode == "quick" else "gpu_recover"
    cfg_err = _gpu_config_error()
    if cfg_err:
        audit(action_name, "unknown", ok=False, mode=mode,
              code="config_error", error=cfg_err)
        raise GpuConfigError(cfg_err)
    rt = _runtime_snapshot()
    if rt["stuck"]:
        msg = ("previous GPU reset attempt is stuck in the kernel; "
               "host power cycle required")
        audit(action_name, rt.get("bdf") or "unknown", ok=False, mode=mode,
              code="stuck", error=msg)
        raise GpuStuck(msg, steps=rt["steps"])
    state = _get_gpu_state()
    if state["blocked"]:
        reason = state["blocked_reason"] or "manual intervention required"
        msg = (f"GPU recovery is blocked: {reason}; call POST /gpu/unblock "
               "after repair")
        audit(action_name, state.get("last_bdf") or "unknown", ok=False,
              mode=mode, code="manual_required",
              reason=state["blocked_reason"], error=msg)
        raise GpuBlocked(msg, reason=state["blocked_reason"])
    if not GPU_LOCK.acquire(blocking=False):
        msg = "GPU reset already in progress"
        audit(action_name, rt.get("bdf") or "unknown", ok=False, mode=mode,
              code="busy", error=msg)
        raise GpuBusy(msg)
    try:
        with _GPU_STATE_LOCK:
            _GPU_CANCEL = cancel
        discovery = None
        try:
            state = _get_gpu_state()
            now = time.time()
            last = float(state.get("last_attempt_epoch") or 0)
            if last > 0 and now - last < GPU_RESET_COOLDOWN:
                left = round(max(0.1, GPU_RESET_COOLDOWN - (now - last)), 1)
                raise GpuCooldown(f"GPU reset cooldown: retry in {left}s", left)
            if state["blocked"]:
                raise GpuBlocked(
                    f"GPU recovery is blocked: "
                    f"{state['blocked_reason'] or 'manual intervention'}",
                    reason=state["blocked_reason"])
            discovery = _discover_gpu()
            info = _preflight_common(discovery, mode)
        except (GpuRefused, GpuCooldown, GpuBlocked, GpuError,
                GpuConfigError) as e:
            audit(action_name,
                  (discovery or {}).get("bdf") or "unknown",
                  ok=False, mode=mode, code=getattr(e, "code", None),
                  error=str(e))
            raise
        steps = []
        attempted = False
        tier = "quick_reset" if mode == "quick" else "recover"
        bdf_at_start = discovery["bdf"] or ""
        with _GPU_STATE_LOCK:
            _GPU_STEPS = steps
            _GPU_RESET_STARTED = time.monotonic()
            _GPU_ACTIVE_STEP = None
            _GPU_MODE = mode
            _GPU_ACTIVE_BDF = bdf_at_start or None

        def step(name, fn, check_cancel=True):
            if check_cancel:
                _check_cancelled()
            _set_runtime_step(name)
            t0 = time.monotonic()
            try:
                detail = fn()
            except GpuStuck as e:
                steps.append({"step": name, "ok": False, "error": str(e),
                              "ms": round((time.monotonic() - t0) * 1000)})
                if not e.steps:
                    e.steps = steps
                raise
            except GpuManualRequired as e:
                steps.append({"step": name, "ok": False, "error": str(e),
                              "ms": round((time.monotonic() - t0) * 1000)})
                if not e.steps:
                    e.steps = steps
                raise
            except GpuRefused as e:
                steps.append({"step": name, "ok": False, "error": str(e),
                              "ms": round((time.monotonic() - t0) * 1000)})
                if not e.steps:
                    e.steps = steps
                raise
            except GpuError as e:
                steps.append({"step": name, "ok": False, "error": str(e),
                              "ms": round((time.monotonic() - t0) * 1000)})
                if not e.steps:
                    e.steps = steps
                raise
            except Exception as e:
                steps.append({"step": name, "ok": False, "error": str(e),
                              "ms": round((time.monotonic() - t0) * 1000)})
                raise GpuError(
                    f"GPU reset failed at {name}: {e}", steps=steps)
            if check_cancel and _gpu_cancelled():
                steps.append({
                    "step": name, "ok": False,
                    "error": "cancelled after timeout; no further steps",
                    "ms": round((time.monotonic() - t0) * 1000)})
                raise GpuStuck(
                    "GPU recovery timed out; aborted remaining hardware "
                    "steps", steps=steps)
            rec = {"step": name, "ok": True,
                   "ms": round((time.monotonic() - t0) * 1000)}
            if detail is not None:
                rec["detail"] = detail
            steps.append(rec)
            return detail

        try:
            try:
                _state_start_attempt(mode, bdf_at_start)
            except OSError as e:
                raise GpuRefused(
                    f"refusing recovery: cannot persist GPU state in "
                    f"{GPU_STATE_DIR}: {e}", code="config_error")
            attempted = True
            if mode == "quick":
                _run_quick_tier(discovery, info, steps, step,
                                rollback_on_failure=True,
                                raise_on_failure=True)
                tier = "quick_reset"
            else:
                tier = _run_recover_tier(steps, step)
            if _runtime_snapshot()["stuck"] or _gpu_cancelled():
                raise GpuStuck(
                    "GPU reset finished after the request timed out; "
                    "host power cycle / unblock required", steps=steps)
            status = gpu_status()
            try:
                _state_mark_success(mode, tier, status.get("bdf"))
            except OSError as e:
                audit("gpu_state_error", status.get("bdf") or bdf_at_start,
                      error=str(e))
            if _runtime_snapshot()["stuck"] or _gpu_cancelled():
                raise GpuStuck(
                    "GPU reset completed after timeout cancellation; "
                    "not reporting success", steps=steps)
            audit("gpu_reset" if mode == "quick" else "gpu_recover",
                  status.get("bdf") or bdf_at_start,
                  ok=True, mode=mode, tier=tier,
                  old_bdf=bdf_at_start, new_bdf=status.get("bdf"),
                  bar2_size_human=status.get("bar2_size_human"),
                  rebar_ctrl=status.get("rebar_ctrl"),
                  rebar_size_index=status.get("rebar_size_index"),
                  health=status.get("health"), steps=steps)
            return {
                "ok": True,
                "mode": mode,
                "tier": tier,
                "device": status.get("bdf") or bdf_at_start,
                "bdf": status.get("bdf"),
                "steps": steps,
                "status": status,
            }
        except BaseException as e:
            suppressed = bool(_runtime_snapshot()["stuck"]
                              or _gpu_cancelled())
            current_bdf = bdf_at_start or None
            if not suppressed:
                try:
                    current_bdf = _discover_gpu()["bdf"] or current_bdf
                except Exception:
                    pass
            if attempted:
                manual = isinstance(e, GpuManualRequired)
                try:
                    _state_mark_failure(
                        mode, e,
                        bdf=current_bdf or bdf_at_start,
                        manual=manual)
                except OSError as se:
                    audit("gpu_state_error", bdf_at_start, error=str(se))
            if isinstance(e, (GpuError, GpuRefused, GpuManualRequired,
                              GpuBlocked, GpuStuck, GpuBusy, GpuCooldown,
                              GpuConfigError)):
                if hasattr(e, "steps") and not e.steps:
                    e.steps = steps
            if not suppressed:
                audit("gpu_reset" if mode == "quick" else "gpu_recover",
                      bdf_at_start or "unknown", ok=False, mode=mode,
                      old_bdf=bdf_at_start,
                      new_bdf=current_bdf,
                      code=getattr(e, "code", None),
                      error=str(e), steps=steps)
            if isinstance(e, OSError):
                raise GpuError(f"GPU reset failed: {e}", steps=steps)
            raise
        finally:
            with _GPU_STATE_LOCK:
                _GPU_ACTIVE_STEP = None
                _GPU_RESET_STARTED = None
                _GPU_STEPS = None
                _GPU_MODE = None
                _GPU_ACTIVE_BDF = None
    finally:
        GPU_LOCK.release()


def gpu_reset():
    """Tier 1 quick reset: unbind xe -> reset_subordinate -> bind xe."""
    return _gpu_action("quick")


def gpu_recover():
    """Full tiered live recovery, including ReBAR 16GiB restoration and
    dedicated root-port remove/rescan when required."""
    return _gpu_action("recover")


def gpu_unblock():
    """Operator clears the latched blocked/failure state after a repair.

    Requires that no recovery worker is still running; a worker stuck in a
    kernel/config write continues to hold the single-flight lock until it
    returns or the sidecar is restarted (host power cycle if truly wedged)."""
    global _GPU_STUCK, _GPU_STUCK_SINCE, _GPU_CANCEL
    if not GPU_LOCK.acquire(blocking=False):
        raise GpuBusy(
            "GPU recovery worker is still running/stuck; cannot unblock "
            "until it exits or the sidecar/host is restarted")
    try:
        ok, err = _probe_state_writable()
        if not ok:
            raise GpuRefused(
                f"cannot write GPU state directory {GPU_STATE_DIR}: {err}",
                code="config_error")
        prior = _get_gpu_state()

        def mut(st):
            st["blocked"] = False
            st["blocked_reason"] = ""
            st["fail_count"] = 0
            st["last_attempt_epoch"] = 0.0
            st["last_action"] = "unblocked"

        try:
            st = _mutate_gpu_state(mut)
        except OSError as e:
            raise GpuRefused(
                f"cannot persist GPU state: {e}", code="config_error")
        with _GPU_STATE_LOCK:
            _GPU_STUCK = False
            _GPU_STUCK_SINCE = None
            _GPU_CANCEL = threading.Event()
        audit("gpu_unblock", _discover_gpu()["bdf"] or "unknown",
              ok=True,
              cleared_blocked_reason=prior.get("blocked_reason", ""))
        return {"ok": True, "blocked": False,
                "state": st, "status": gpu_status()}
    finally:
        GPU_LOCK.release()


def _gpu_action_with_timeout(mode):
    """Run recovery in a daemon thread so a hung kernel sysfs/config write
    cannot hold the HTTP connection open forever. On timeout cancel further
    steps, latch stuck and persistent blocked state (host power cycle /
    unblock required)."""
    global _GPU_STUCK, _GPU_STUCK_SINCE
    box = {}
    cancel = threading.Event()

    def run():
        try:
            box["result"] = _gpu_action(mode, cancel)
        except BaseException as e:
            box["error"] = e

    t = threading.Thread(target=run, name=f"gpu-{mode}", daemon=True)
    t.start()
    t.join(GPU_RESET_TIMEOUT)
    timed_out = False
    timed_out_snapshot = None
    if t.is_alive():
        timed_out = True
        # Capture diagnostics at the timeout instant: the worker's finally
        # block clears runtime globals if cancellation makes it exit during the
        # brief grace period below.
        with _GPU_STATE_LOCK:
            timed_out_snapshot = {
                "steps": list(_GPU_STEPS or []),
                "active_step": _GPU_ACTIVE_STEP,
                "bdf": _GPU_ACTIVE_BDF,
            }
        cancel.set()
        # Give a worker that was just finishing a brief grace period; if it
        # completed successfully before noticing cancellation, honour it
        # rather than latching a spurious reset_stuck.
        t.join(0.25)
    if "result" not in box and (t.is_alive() or timed_out):
        with _GPU_STATE_LOCK:
            _GPU_STUCK = True
            _GPU_STUCK_SINCE = time.monotonic()
            current_steps = list(_GPU_STEPS or [])
            active_bdf = _GPU_ACTIVE_BDF
            active_step = _GPU_ACTIVE_STEP
        snap = timed_out_snapshot or {}
        partial = current_steps if current_steps else snap.get("steps", [])
        if active_bdf is None:
            active_bdf = snap.get("bdf")
        if active_step is None:
            active_step = snap.get("active_step")
        try:
            _state_mark_stuck()
        except OSError:
            pass
        audit("gpu_reset" if mode == "quick" else "gpu_recover",
              active_bdf or "unknown", ok=False, mode=mode,
              code="stuck",
              error=f"timeout after {GPU_RESET_TIMEOUT:g}s "
                    f"(step={active_step or 'unknown'})",
              steps=partial)
        # Diagnose the exact critical section in flight, including the active
        # step (a remove write can take effect before its step record lands).
        removed = any(
            s.get("step") == "remove_root_port" and s.get("ok")
            for s in partial)
        rescanned = any(
            s.get("step") == "rescan" and s.get("ok") for s in partial)
        removed_power = any(
            s.get("step") == "remove_root_port_power" and s.get("ok")
            for s in partial)
        rescanned_power = any(
            s.get("step") == "rescan_after_power" and s.get("ok")
            for s in partial)
        reenumerated = any(
            s.get("step") in ("wait_reenumerate", "wait_reenumerate_power")
            and s.get("ok") for s in partial)
        verified = any(
            s.get("step") == "verify_after_rescan" and s.get("ok")
            for s in partial)
        critical_steps = {
            "remove_root_port", "settle_remove", "rescan", "settle_rescan",
            "wait_reenumerate", "remove_root_port_power",
            "settle_remove_power", "rescan_after_power",
            "settle_rescan_power", "wait_reenumerate_power",
        }
        critical_active = active_step in critical_steps
        if reenumerated and not verified:
            msg = (
                f"GPU recovery timed out after the B580 re-enumerated but "
                f"before verification completed (after "
                f"{GPU_RESET_TIMEOUT:g}s; active step "
                f"{active_step or 'unknown'}); do not power-cycle: verify "
                "GET /gpu/status, POST /gpu/unblock, then POST /gpu/recover "
                "(bind_existing if unbound)")
        elif ((removed and not rescanned) or
              (removed_power and not rescanned_power) or critical_active):
            msg = (
                f"GPU recovery timed out during the root-port remove/rescan "
                f"critical section (after {GPU_RESET_TIMEOUT:g}s; active step "
                f"{active_step or 'unknown'}); the sidecar continues that "
                "section in the background. Do not power-cycle first: run a "
                "global PCI rescan / let host autoheal finish, then "
                "POST /gpu/unblock after verifying health")
        else:
            msg = (
                f"GPU recovery did not finish within "
                f"{GPU_RESET_TIMEOUT:g}s at step {active_step or 'unknown'}; "
                "further steps cancelled and blocked state latched (verify "
                "dmesg/status; host power cycle only if a kernel write is "
                "truly wedged; unblock after repair)")
        raise GpuStuck(msg, steps=partial)
    if "error" in box:
        raise box["error"]
    return box["result"]


def gpu_reset_with_timeout():
    return _gpu_action_with_timeout("quick")


def gpu_recover_with_timeout():
    return _gpu_action_with_timeout("recover")


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

ROUTES = [
    (re.compile(r"^/health$"), "GET", "health"),
    (re.compile(r"^/capabilities$"), "GET", "capabilities"),
    (re.compile(r"^/audit$"), "GET", "audit"),
    (re.compile(r"^/gpu/status$"), "GET", "gpu_status"),
    (re.compile(r"^/gpu/reset$"), "POST", "gpu_reset"),
    (re.compile(r"^/gpu/recover$"), "POST", "gpu_recover"),
    (re.compile(r"^/gpu/unblock$"), "POST", "gpu_unblock"),
    (re.compile(r"^/drives$"), "GET", "drives"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)$"), "GET", "drive"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/disc$"), "GET", "disc"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/identity$"), "GET", "identity"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/health$"), "GET", "drive_health"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/profiles$"), "GET", "profiles"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/speed$"), "GET", "speed_get"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/(open|close|cycle)$"), "POST", "tray"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/speed$"), "POST", "speed"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/speed/probe$"), "POST", "speed_probe"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/diag$"), "POST", "diag"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/usb/reset$"), "POST", "usb_reset"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/recover$"), "POST", "recover"),
    (re.compile(r"^/drive/([A-Za-z0-9]+)/scsi$"), "POST", "scsi"),
]

REQ_LIMIT = threading.BoundedSemaphore(8)
AUDIT = []
AUDIT_LOCK = threading.Lock()


def audit(action, dev, **detail):
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "action": action, "device": dev, **detail}
    with AUDIT_LOCK:
        AUDIT.append(rec)
        del AUDIT[:-500]
    try:
        print("audit " + json.dumps(rec, separators=(",", ":")), flush=True)
    except Exception:
        pass


OPTICAL_MAJOR = 11


def discover():
    """Current optical block devices, sorted. Recomputed per request so a
    newly attached drive works without editing the container."""
    import glob
    return sorted(glob.glob("/dev/sr[0-9]*"),
                  key=lambda p: int(re.sub(r"\D", "", p) or 0))


def resolve_dev(token):
    """Accept an index (0,1,...) or a name (sr0, /dev/sr0).

    Whatever is supplied, it must resolve to an existing *block* device whose
    major number is 11 - optical. The device cgroup enforces the same thing,
    but checking here means a wrong request fails with a clear message rather
    than an EPERM mystery.
    """
    token = str(token)
    if token.isdigit():
        devs = discover()
        i = int(token)
        if i >= len(devs):
            raise KeyError(token)
        dev = devs[i]
    else:
        dev = token if token.startswith("/") else f"/dev/{token}"
    if not re.fullmatch(r"/dev/sr[0-9]+", dev):
        raise ValueError(f"{dev} is not an optical device name (/dev/srN)")
    try:
        st = os.stat(dev)
    except OSError:
        raise KeyError(dev)
    import stat as _stat
    if not _stat.S_ISBLK(st.st_mode):
        raise ValueError(f"{dev} is not a block device")
    if os.major(st.st_rdev) != OPTICAL_MAJOR:
        raise ValueError(f"{dev} is major {os.major(st.st_rdev)}, not optical")
    return dev


def capabilities():
    """Tokenless machine-readable capability manifest (capabilities/v1)."""
    bdf_pin = GPU_BDF or None
    return {
        "schema": SCHEMA,
        "service": SERVICE,
        "version": VERSION,
        "description": ("Control plane for optical drives and Intel Arc B580 "
                        "live wedge recovery; never reads media data or writes "
                        "discs."),
        "auth": {"required": False, "scheme": "none"},
        "warning": ("No authentication: trusted internal Docker network only; "
                    "never publish port 9000."),
        "trusted_network_only": True,
        "health": "/health",
        "capabilities": [
            {
                "name": "optical_drives",
                "summary": ("Inspect and control optical drives: trays, "
                            "spindle speed and read-only SCSI commands."),
                "actions": [
                    "drive.list", "drive.status", "drive.disc",
                    "drive.identity", "drive.health", "drive.profiles",
                    "drive.speed.get", "drive.tray.open",
                    "drive.tray.close", "drive.tray.cycle",
                    "drive.speed.set", "drive.speed.probe", "drive.diag",
                    "drive.usb_reset", "drive.recover", "drive.scsi_read",
                ],
                "endpoints": [
                    "GET /drives", "GET /drive/{id}", "GET /drive/{id}/disc",
                    "GET /drive/{id}/identity", "GET /drive/{id}/health",
                    "GET /drive/{id}/profiles", "GET /drive/{id}/speed",
                    "POST /drive/{id}/open", "POST /drive/{id}/close",
                    "POST /drive/{id}/cycle", "POST /drive/{id}/speed",
                    "POST /drive/{id}/speed/probe", "POST /drive/{id}/diag",
                    "POST /drive/{id}/usb/reset",
                    "POST /drive/{id}/recover", "POST /drive/{id}/scsi",
                ],
                "limits": {
                    "drives": drv(),
                    "pinned": bool(DRIVES),
                    "device_selector": "srN, /dev/srN, or discovery index",
                    "optical_block_major": OPTICAL_MAJOR,
                    "presets_kbps": dict(PRESETS),
                    "scsi_readonly_opcodes": [
                        f"0x{op:02x}" for op in sorted(SCSI_READONLY)
                    ],
                    "scsi_response_max_bytes": 65536,
                    "busy_guard": ("tray changes refused while another "
                                   "process holds the drive"),
                },
            },
            {
                "name": "gpu_status",
                "summary": ("Read-only PCI/DRM/ReBAR state of the Intel Arc "
                            "B580 discovered by PCI ID under the dedicated "
                            "root port."),
                "actions": ["gpu.status"],
                "endpoints": ["GET /gpu/status"],
                "limits": {
                    "discovery": "pci_id_under_root_port",
                    "configured_bdf": bdf_pin,
                    "dynamic_bdf": True,
                    "root_port": GPU_ROOT_PORT,
                    "fixed_root_port": GPU_ROOT_PORT,
                    "expected_device": f"{GPU_VENDOR}:{GPU_DEVICE}",
                    "read_only": True,
                    "bar2_required_bytes": EXPECTED_BAR2_BYTES,
                    "rebar_required": True,
                },
            },
            {
                "name": "gpu_reset",
                "summary": ("Tier 1 quick B580 recovery: unbind xe, "
                            "secondary-bus reset at the dedicated root port, "
                            "rebind xe. Refuses small BAR; use /gpu/recover."),
                "actions": ["gpu.reset"],
                "endpoints": ["POST /gpu/reset"],
                "limits": {
                    "mode": "quick_tier1",
                    "configured_bdf": bdf_pin,
                    "dynamic_bdf": True,
                    "fixed_root_port": GPU_ROOT_PORT,
                    "expected_device": f"{GPU_VENDOR}:{GPU_DEVICE}",
                    "single_flight": True,
                    "in_progress": GPU_LOCK.locked(),
                    "cooldown_s": GPU_RESET_COOLDOWN,
                    "timeout_s": GPU_RESET_TIMEOUT,
                    "settle_s": GPU_RESET_SETTLE,
                    "max_failures": GPU_MAX_FAILURES,
                    "persistent_state": True,
                    "requires_no_body": True,
                    "caller_must_stop_gpu_workloads": True,
                    "resets_whole_root_port_subtree": True,
                    "refuses_small_bar": True,
                },
            },
            {
                "name": "gpu_recover",
                "summary": ("Tiered live B580 recovery: standard reset, "
                            "root-port PM reset / remove+rescan, 16GiB "
                            "ReBAR restoration, dynamic BDF re-discovery."),
                "actions": ["gpu.recover"],
                "endpoints": ["POST /gpu/recover"],
                "limits": {
                    "mode": "tiered_live",
                    "configured_bdf": bdf_pin,
                    "dynamic_bdf": True,
                    "fixed_root_port": GPU_ROOT_PORT,
                    "expected_device": f"{GPU_VENDOR}:{GPU_DEVICE}",
                    "single_flight": True,
                    "in_progress": GPU_LOCK.locked(),
                    "cooldown_s": GPU_RESET_COOLDOWN,
                    "timeout_s": GPU_RESET_TIMEOUT,
                    "rescan_timeout_s": GPU_RESCAN_TIMEOUT,
                    "max_failures": GPU_MAX_FAILURES,
                    "persistent_state": True,
                    "requires_no_body": True,
                    "caller_must_stop_gpu_workloads": True,
                    "resets_whole_root_port_subtree": True,
                    "may_remove_readd_root_port": True,
                    "requires_16g_rebar": True,
                    "manual_required_http": 503,
                },
            },
            {
                "name": "gpu_unblock",
                "summary": ("Operator clears the latched GPU blocked/failure "
                            "state after a manual repair or reboot."),
                "actions": ["gpu.unblock"],
                "endpoints": ["POST /gpu/unblock"],
                "limits": {
                    "requires_no_body": True,
                    "clears": ["blocked", "blocked_reason", "fail_count",
                               "cooldown"],
                },
            },
            {
                "name": "audit",
                "summary": ("Recent control actions in memory and on stdout "
                            "(docker logs)."),
                "actions": ["audit.list"],
                "endpoints": ["GET /audit"],
                "limits": {"max_entries": 500},
            },
        ],
    }


class Handler(BaseHTTPRequestHandler):
    server_version = f"{SERVICE}/{VERSION}"

    def setup(self):
        super().setup()
        try:
            # Bound request/body reads so stalled clients cannot tie up the
            # 8 request slots indefinitely.
            self.connection.settimeout(10.0)
        except OSError:
            pass

    def log_message(self, fmt, *args):
        print("%s %s" % (self.address_string(), fmt % args), flush=True)

    def _send(self, code, obj, headers=None):
        body = json.dumps(obj, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _parse_content_length(self):
        vals = self.headers.get_all("Content-Length") or []
        nums = []
        for raw in vals:
            for part in str(raw).split(","):
                part = part.strip()
                if part == "" or not part.isascii() or not part.isdigit():
                    raise ValueError("invalid Content-Length")
                n = int(part)
                nums.append(n)
        if not nums:
            return 0
        if len(set(nums)) > 1:
            raise ValueError("conflicting Content-Length headers")
        return nums[0]

    def _read_exact_body(self, n):
        chunks = []
        left = n
        while left > 0:
            chunk = self.rfile.read(left)
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        data = b"".join(chunks)
        if len(data) != n:
            raise ValueError("truncated request body")
        return data

    def _json_body(self, cap=8192):
        if self.headers.get("Transfer-Encoding"):
            raise ValueError("chunked body not supported")
        n = self._parse_content_length()
        if n > cap:
            raise ValueError(f"body too large (limit {cap} bytes)")
        raw = self._read_exact_body(n) if n else b"{}"
        obj = json.loads(raw or b"{}")
        if not isinstance(obj, dict):
            raise ValueError("JSON body must be an object")
        return obj

    def _route(self, method):
        if not REQ_LIMIT.acquire(blocking=False):
            return self._send(429, {"error": "busy; try again"})
        try:
            return self._dispatch(method)
        finally:
            REQ_LIMIT.release()

    def _dispatch(self, method):
        path = self.path.split("?")[0]
        path_exists = False
        for rx, want, name in ROUTES:
            m = rx.match(path)
            if not m:
                continue
            path_exists = True
            if want != method:
                continue          # same path, other verb - keep looking
            try:
                return getattr(self, "h_" + name)(m)
            except KeyError as e:
                return self._send(404, {"error": f"no drive {e}"})
            except GpuCooldown as e:
                retry = max(1, int(e.retry_after + 0.999))
                return self._send(
                    429, {"error": str(e), "code": "cooldown",
                          "retry_after": e.retry_after},
                    headers={"Retry-After": str(retry)})
            except GpuBusy as e:
                return self._send(409, {"error": str(e), "code": "busy"})
            except GpuBlocked as e:
                return self._send(503, {
                    "error": str(e), "code": "manual_required",
                    "blocked": True, "reason": e.reason,
                    "blocked_reason": e.reason, "steps": e.steps})
            except GpuManualRequired as e:
                return self._send(503, {
                    "error": str(e), "code": "manual_required",
                    "manual_required": True, "reason": e.reason,
                    "steps": e.steps})
            except GpuStuck as e:
                return self._send(504, {"error": str(e), "code": "stuck",
                                        "steps": e.steps})
            except GpuRefused as e:
                return self._send(412, {"error": str(e), "code": e.code,
                                        "steps": e.steps})
            except GpuConfigError as e:
                return self._send(500, {"error": str(e),
                                        "code": "config_error"})
            except GpuError as e:
                out = {"error": str(e), "code": "reset_failed",
                       "steps": e.steps}
                if getattr(e, "pending_rescan", False):
                    out["pending_rescan"] = True
                return self._send(500, out)
            except OSError as e:
                return self._send(500, {"error": str(e), "errno": e.errno})
            except ScsiError as e:
                return self._send(500, {"error": str(e), "errno": e.errno,
                                        "scsi_status": e.status})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except RuntimeError as e:
                return self._send(409, {"error": str(e)})
        if path_exists:
            return self._send(405, {"error": f"{method} not allowed on {path}"})
        return self._send(404, {"error": "no such endpoint"})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    # --- endpoints ---------------------------------------------------------

    def h_health(self, m):
        return self._send(200, {"ok": True, "service": SERVICE,
                                "version": VERSION,
                                "capabilities": "/capabilities",
                                "drives": drv(),
                                "pinned": bool(DRIVES)})

    def h_capabilities(self, m):
        return self._send(200, capabilities())

    def h_gpu_status(self, m):
        return self._send(200, gpu_status())

    def _reject_gpu_body(self, path):
        if self.headers.get("Transfer-Encoding"):
            self._send(400, {"error": "chunked body not supported"},
                       headers={"Connection": "close"})
            return True
        try:
            n = self._parse_content_length()
        except ValueError as e:
            self._send(400, {"error": str(e)},
                       headers={"Connection": "close"})
            return True
        if n > 1024:
            self._send(413, {"error": "body too large"},
                       headers={"Connection": "close"})
            return True
        if n:
            try:
                raw = self._read_exact_body(n)
            except ValueError as e:
                self._send(400, {"error": str(e)},
                           headers={"Connection": "close"})
                return True
            if raw:
                self._send(400, {"error": f"POST {path} takes no body"},
                           headers={"Connection": "close"})
                return True
        return False

    def h_gpu_reset(self, m):
        if self._reject_gpu_body("/gpu/reset"):
            return
        return self._send(200, gpu_reset_with_timeout())

    def h_gpu_recover(self, m):
        if self._reject_gpu_body("/gpu/recover"):
            return
        return self._send(200, gpu_recover_with_timeout())

    def h_gpu_unblock(self, m):
        if self._reject_gpu_body("/gpu/unblock"):
            return
        return self._send(200, gpu_unblock())

    def h_drives(self, m):
        return self._send(200, [drive_summary(d) for d in drv()])

    def h_drive(self, m):
        dev = resolve_dev(m.group(1))
        return self._send(200, drive_summary(dev))

    def h_disc(self, m):
        dev = resolve_dev(m.group(1))
        with lock_for(dev):
            info = drive_summary(dev)
            info["disc"] = disc_info(dev)
            try:
                info["copyright"] = copyright_info(dev)
            except ScsiError as e:
                info["copyright"] = {"error": str(e)}
        return self._send(200, info)

    def h_identity(self, m):
        dev = resolve_dev(m.group(1))
        with lock_for(dev):
            try:
                info = inquiry(dev)
            except Exception as e:              # never drop the connection
                return self._send(502, {"device": dev, "error": str(e),
                                        "type": type(e).__name__})
        return self._send(200, {"device": dev, "identity": info})

    def h_drive_health(self, m):
        dev = resolve_dev(m.group(1))
        with lock_for(dev):
            return self._send(200, {"device": dev,
                                    "health": drive_health(dev)})

    def h_profiles(self, m):
        dev = resolve_dev(m.group(1))
        with lock_for(dev):
            return self._send(200, {"device": dev, "features": profiles(dev)})

    def h_speed_get(self, m):
        dev = resolve_dev(m.group(1))
        with lock_for(dev):
            return self._send(200, {"device": dev, "speed": current_speed(dev)})

    def h_audit(self, m):
        with AUDIT_LOCK:
            return self._send(200, list(AUDIT))

    def h_tray(self, m):
        dev = resolve_dev(m.group(1))
        action = m.group(2)
        wait = 4.0
        speed = None
        if "?" in self.path:
            q = self.path.split("?", 1)[1]
            for part in q.split("&"):
                if part.startswith("wait="):
                    wait = max(1.0, min(30.0, float(part[5:])))
                elif part.startswith("speed="):
                    speed = part[6:]
        with lock_for(dev):
            st = tray_action(dev, action, wait)
            applied = None
            if speed:
                kbps = PRESETS.get(speed)
                if kbps is None:
                    kbps = int(speed)
                applied = set_speed(dev, kbps)
        audit("tray", dev, action=action, tray=st, kbps=applied)
        body = {"device": dev, "action": action, "tray": st}
        if applied:
            body["kbps"] = applied
        return self._send(200, body)

    def h_speed(self, m):
        dev = resolve_dev(m.group(1))
        try:
            body = self._json_body()
        except (ValueError, json.JSONDecodeError) as e:
            return self._send(400, {"error": f"bad body: {e}"})
        if "preset" in body:
            name = str(body["preset"])
            if name not in PRESETS:
                return self._send(400, {"error": f"unknown preset {name}",
                                        "presets": sorted(PRESETS)})
            kbps = PRESETS[name]
        else:
            try:
                kbps = int(body.get("kbps"))
            except (TypeError, ValueError):
                return self._send(400, {"error": "give {\"kbps\": N} or "
                                                 "{\"preset\": NAME}",
                                        "presets": sorted(PRESETS)})
        with lock_for(dev):
            applied = set_speed(dev, kbps)
        audit("speed", dev, **applied)
        return self._send(200, {"device": dev, **applied,
                                "mbps": round(applied["kbps"] / 1000.0, 2)})

    def h_speed_probe(self, m):
        dev = resolve_dev(m.group(1))
        try:
            body = self._json_body()
        except (ValueError, json.JSONDecodeError) as e:
            return self._send(400, {"error": f"bad body: {e}"})
        try:
            kbps = int(body.get("kbps", PRESETS["dvd4x"]))
        except (TypeError, ValueError):
            return self._send(400, {"error": "kbps must be an integer"})
        with lock_for(dev):
            kbps, results = speed_matrix(dev, kbps)
        audit("speed_probe", dev, kbps=kbps,
              ok=[r["variant"] for r in results if r["ok"]])
        return self._send(200, {"device": dev, "kbps": kbps,
                                "variants": results})

    def h_diag(self, m):
        dev = resolve_dev(m.group(1))
        out = {"device": dev, "checks": {}}
        with lock_for(dev):
            for name, fn in (
                ("read_disc_structure", lambda: len(disc_structure(dev, 0x00))),
                ("set_cd_speed_max", lambda: set_speed(dev, 0xFFFF)),
                ("start_stop_unit", lambda: sg_io(
                    dev, bytes([0x1B, 0, 0, 0, 0x00, 0])) and 0),
            ):
                try:
                    out["checks"][name] = {"ok": True, "result": fn()}
                except ScsiError as e:
                    out["checks"][name] = {"ok": False, "error": str(e),
                                           "errno": e.errno}
        return self._send(200, out)

    def h_usb_reset(self, m):
        dev = resolve_dev(m.group(1))
        with lock_for(dev):
            info = usb_reset(dev)
        audit("usb_reset", dev, **info)
        return self._send(200, {"device": dev, "usb": info})

    def h_recover(self, m):
        dev = resolve_dev(m.group(1))
        with lock_for(dev):
            res = recover(dev)
        audit("recover", dev, result=res.get("result"))
        return self._send(200, res)

    def h_scsi(self, m):
        dev = resolve_dev(m.group(1))
        try:
            body = self._json_body()
        except (ValueError, json.JSONDecodeError) as e:
            return self._send(400, {"error": f"bad body: {e}"})
        cdb = body.get("cdb")
        if not isinstance(cdb, str):
            return self._send(400, {"error": "give {\"cdb\": \"12 00 00 00 24 00\","
                                             " \"len\": 36}"})
        try:
            length = int(body.get("len", 36))
        except (TypeError, ValueError):
            return self._send(400, {"error": "len must be an integer"})
        with lock_for(dev):
            out = scsi_read(dev, cdb, length)
        audit("scsi", dev, cdb=out["cdb"], len=out["len"])
        return self._send(200, out)


def main():
    missing = [n for _, _, n in ROUTES if not hasattr(Handler, "h_" + n)]
    if missing:
        raise SystemExit(f"missing handlers: {missing}")
    cfg_err = _gpu_config_error()
    if cfg_err:
        raise SystemExit(cfg_err)
    srv = ThreadingHTTPServer((LISTEN, PORT), Handler)
    print(f"agent-hardware-control-bridge listening on {LISTEN}:{PORT} "
          f"drives={drv()}", flush=True)
    try:
        st = gpu_status()
        if st.get("blocked"):
            print("warning: GPU recovery is blocked: "
                  f"{st.get('blocked_reason') or 'manual intervention'}; "
                  "POST /gpu/unblock after repair", flush=True)
        if st.get("present"):
            bad = [k for k, ok in st.get("sysfs_writable", {}).items()
                   if not ok]
            if bad:
                print("warning: GPU sysfs paths not writable in container: "
                      f"{', '.join(bad)}; check compose sysfs mounts",
                      flush=True)
            if not st.get("config_writable"):
                print("warning: GPU PCI config is not writable; ReBAR "
                      "restoration will fail", flush=True)
            if not st.get("state_writable"):
                print("warning: GPU state directory is not writable; "
                      "recovery will refuse with 412", flush=True)
            if st.get("issues"):
                print("warning: GPU health issues: "
                      f"{', '.join(st['issues'])}", flush=True)
    except Exception:
        pass
    srv.serve_forever()


if __name__ == "__main__":
    main()
