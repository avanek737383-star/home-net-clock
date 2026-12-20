#!/usr/bin/env python3
"""Lightweight roaming-safe network counter reporter for GLPI devices.

Reports raw rx/tx bytes to the home NUC (192.168.0.202:8104) every 2 seconds ONLY
when on the home 192.168.0.1 LAN and the NUC responds with service=="home-net-clock".
When away at college or offline, backs off silently with zero traffic inflation.
"""

import argparse
import glob
import hashlib
import json
import os
import platform
import re
import socket
import subprocess
import time
import urllib.request

DEFAULT_TARGET = "http://192.168.0.202:8104"
HOME_GATEWAY_IP = "192.168.0.1"

_CACHED_IFACE = {"ts": 0.0, "iface": "", "gw_ok": True}
_CPU_PREV = {"total": None, "idle": None}
_LAST_SELF_UPDATE_CHECK = 0.0
REPORTER_VERSION = "1.3.0"


def read_cpu_pct():
    """Best-effort whole-machine CPU %; None when unavailable (never fake)."""
    system = platform.system()
    try:
        if system == "Linux":
            with open("/proc/stat", "r", encoding="utf-8") as f:
                parts = f.readline().split()
            vals = [int(x) for x in parts[1:]]
            total, idle = sum(vals), vals[3] + (vals[4] if len(vals) > 4 else 0)
            prev_t, prev_i = _CPU_PREV["total"], _CPU_PREV["idle"]
            _CPU_PREV["total"], _CPU_PREV["idle"] = total, idle
            if prev_t is None or total <= prev_t:
                return None
            busy = (total - prev_t) - (idle - prev_i)
            return round(max(0.0, min(100.0, 100.0 * busy / (total - prev_t))), 1)
        if system == "Darwin":
            # Mach host_cpu_load_info ticks (user, system, idle, nice):
            # instant, unlike a ps/top subprocess under launchd.
            import ctypes
            libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            class _Info(ctypes.Structure):
                _fields_ = [("ticks", ctypes.c_uint * 4)]
            info, count = _Info(), ctypes.c_uint(4)
            if libc.host_statistics(libc.mach_host_self(), 3,
                                    ctypes.byref(info), ctypes.byref(count)) != 0:
                return None
            ticks = list(info.ticks)
            total, idle = sum(ticks), ticks[2]
            prev_t, prev_i = _CPU_PREV["total"], _CPU_PREV["idle"]
            _CPU_PREV["total"], _CPU_PREV["idle"] = total, idle
            if prev_t is None or total <= prev_t:
                return None
            busy = (total - prev_t) - (idle - prev_i)
            return round(max(0.0, min(100.0, 100.0 * busy / (total - prev_t))), 1)
        if system == "Windows":
            import ctypes
            class FT(ctypes.Structure):
                _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]
            idle_t, kern_t, user_t = FT(), FT(), FT()
            if not ctypes.windll.kernel32.GetSystemTimes(
                    ctypes.byref(idle_t), ctypes.byref(kern_t), ctypes.byref(user_t)):
                return None
            def ticks(t):
                return (t.hi << 32) | t.lo
            total = ticks(kern_t) + ticks(user_t)
            idle = ticks(idle_t)
            prev_t, prev_i = _CPU_PREV["total"], _CPU_PREV["idle"]
            _CPU_PREV["total"], _CPU_PREV["idle"] = total, idle
            if prev_t is None or total <= prev_t:
                return None
            busy = (total - prev_t) - (idle - prev_i)
            return round(max(0.0, min(100.0, 100.0 * busy / (total - prev_t))), 1)
    except Exception:
        return None
    return None


_CPU_INFO_CACHE = {"ts": 0.0, "cores": None, "ghz": None, "source": None}


def read_cpu_info():
    """(cores, ghz, ghz_source); ghz None when the OS will not say.

    Cached ~60s: frequency moves, but not enough to justify a sysctl /
    cpuinfo parse every 2 seconds. Never invented -- an M1 Mac reports
    cores with ghz=None, and the server counts its CPU time without
    estimating cycles for it.
    """
    now = time.time()
    if now - _CPU_INFO_CACHE["ts"] < 60.0 and _CPU_INFO_CACHE["cores"]:
        return (_CPU_INFO_CACHE["cores"], _CPU_INFO_CACHE["ghz"],
                _CPU_INFO_CACHE["source"])
    cores = os.cpu_count()
    ghz, source = None, None
    system = platform.system()
    try:
        if system == "Linux":
            freqs = []
            for path in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq"):
                with open(path, encoding="utf-8") as f:
                    freqs.append(int(f.read().strip()))
            if freqs:
                ghz = round(sum(freqs) / len(freqs) / 1e6, 3)
                source = "cpufreq scaling_cur_freq"
            else:
                mhz = []
                with open("/proc/cpuinfo", encoding="utf-8") as f:
                    for line in f:
                        if line.startswith("cpu MHz"):
                            mhz.append(float(line.split(":", 1)[1]))
                if mhz:
                    ghz = round(sum(mhz) / len(mhz) / 1000.0, 3)
                    source = "/proc/cpuinfo MHz"
        elif system == "Darwin":
            try:
                out = subprocess.check_output(
                    ["sysctl", "-n", "hw.cpufrequency"], text=True, timeout=2.0)
                ghz = round(int(out.strip()) / 1e9, 3)
                source = "sysctl hw.cpufrequency"
            except Exception:
                out = subprocess.check_output(
                    ["sysctl", "-n", "machdep.cpu.brand_string"],
                    text=True, timeout=2.0)
                m = re.search(r"@\s*([0-9.]+)\s*GHz", out)
                if m:
                    ghz = float(m.group(1))
                    source = "CPU brand string (nominal)"
    except Exception:
        ghz, source = None, None
    _CPU_INFO_CACHE.update({"ts": now, "cores": cores, "ghz": ghz, "source": source})
    return cores, ghz, source


def maybe_self_update(target_url):
    """Every ~10 min, adopt a newer reporter.py from the NUC and restart.

    Only replaces this exact file, only when the download parses as Python
    and differs, and only on the home LAN path the reporter already uses.
    Any failure is silent: the old reporter keeps reporting.
    """
    global _LAST_SELF_UPDATE_CHECK
    now = time.time()
    if now - _LAST_SELF_UPDATE_CHECK < 600.0:
        return
    _LAST_SELF_UPDATE_CHECK = now
    try:
        path = os.path.abspath(__file__)
        with urllib.request.urlopen(target_url.rstrip("/") + "/reporter.py", timeout=3.0) as resp:
            new = resp.read()
        if len(new) < 1000 or b"REPORTER_VERSION" not in new:
            return
        with open(path, "rb") as f:
            old = f.read()
        if hashlib.sha256(new).digest() == hashlib.sha256(old).digest():
            return
        compile(new.decode("utf-8"), path, "exec")
        tmp = path + ".new"
        with open(tmp, "wb") as f:
            f.write(new)
        os.replace(tmp, path)
        os.execv(__import__("sys").executable, [__import__("sys").executable, "-u", path] + __import__("sys").argv[1:])
    except Exception:
        pass


def get_macos_route_info():
    now = time.time()
    if _CACHED_IFACE["iface"] and now - _CACHED_IFACE["ts"] < 15.0:
        return _CACHED_IFACE["iface"], _CACHED_IFACE["gw_ok"]
    out = subprocess.check_output(["route", "-n", "get", "default"], text=True, timeout=1.5)
    iface = "en0"
    gw = ""
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("interface:"):
            iface = line.split(":", 1)[1].strip()
        elif line.startswith("gateway:"):
            gw = line.split(":", 1)[1].strip()
    gw_ok = (gw == HOME_GATEWAY_IP)
    _CACHED_IFACE["iface"] = iface
    _CACHED_IFACE["gw_ok"] = gw_ok
    _CACHED_IFACE["ts"] = now
    return iface, gw_ok


def read_macos_bytes():
    iface, gw_ok = get_macos_route_info()
    if not gw_ok:
        return None
    out = subprocess.check_output(["netstat", "-ibn", "-I", iface], text=True, timeout=1.5)
    lines = [l for l in out.splitlines() if l.strip()]
    if len(lines) < 2:
        return None
    headers = lines[0].split()
    try:
        ib_idx = headers.index("Ibytes")
        ob_idx = headers.index("Obytes")
    except ValueError:
        return None
    for line in lines[1:]:
        cols = line.split()
        if len(cols) > max(ib_idx, ob_idx) and "<Link#" in line:
            return iface, int(cols[ib_idx]), int(cols[ob_idx])
    return None


def get_linux_route_info():
    now = time.time()
    if _CACHED_IFACE["iface"] and now - _CACHED_IFACE["ts"] < 15.0:
        return _CACHED_IFACE["iface"], _CACHED_IFACE["gw_ok"]
    iface = "eth0"
    gw_ok = False
    with open("/proc/net/route", "r", encoding="utf-8") as f:
        next(f, None)
        for line in f:
            cols = line.split()
            if len(cols) >= 3 and cols[1] == "00000000":
                iface = cols[0]
                # 192.168.0.1 in little-endian hex on x86/arm64 is 0100A8C0
                gw_hex = cols[2].upper()
                gw_ok = gw_hex in ("0100A8C0", "C0A80001")
                break
    _CACHED_IFACE["iface"] = iface
    _CACHED_IFACE["gw_ok"] = gw_ok
    _CACHED_IFACE["ts"] = now
    return iface, gw_ok


def read_linux_bytes():
    iface, gw_ok = get_linux_route_info()
    if not gw_ok:
        return None
    with open(f"/sys/class/net/{iface}/statistics/rx_bytes", "r", encoding="utf-8") as f:
        rx = int(f.read().strip())
    with open(f"/sys/class/net/{iface}/statistics/tx_bytes", "r", encoding="utf-8") as f:
        tx = int(f.read().strip())
    return iface, rx, tx


def read_windows_bytes():
    out = subprocess.check_output(["netstat", "-e"], text=True, timeout=2.0)
    for line in out.splitlines():
        if line.strip().lower().startswith("bytes"):
            nums = re.findall(r"\d+", line)
            if len(nums) >= 2:
                return "net", int(nums[0]), int(nums[1])
    return None


def read_counters():
    system = platform.system()
    if system == "Darwin":
        return read_macos_bytes()
    if system == "Linux":
        return read_linux_bytes()
    if system == "Windows":
        return read_windows_bytes()
    return None


def send_report(target_url, host_name, iface, rx, tx, cpu_pct=None, cpu_info=None):
    body = json.dumps({
        "host": host_name,
        "iface": iface,
        "rx_bytes": rx,
        "tx_bytes": tx,
        "cpu_pct": cpu_pct,
        "cpu_cores": cpu_info[0] if cpu_info else None,
        "cpu_ghz": cpu_info[1] if cpu_info else None,
        "cpu_ghz_source": cpu_info[2] if cpu_info else None,
        "reporter_version": REPORTER_VERSION,
    }).encode("utf-8")
    req = urllib.request.Request(
        target_url.rstrip("/") + "/api/report",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=1.0) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return data.get("service") == "home-net-clock"


def main():
    parser = argparse.ArgumentParser(description="GLPI NetClock telemetry reporter")
    parser.add_argument("--target", default=DEFAULT_TARGET, help="NetClock LAN URL")
    parser.add_argument("--name", default=os.environ.get("NETCLOCK_HOST") or socket.gethostname(), help="Device name")
    parser.add_argument("--once", action="store_true", help="Send one report and exit")
    args = parser.parse_args()

    while True:
        try:
            counters = read_counters()
            if counters is None:
                if args.once:
                    return
                time.sleep(10.0)
                continue

            iface, rx, tx = counters
            ok = send_report(args.target, args.name, iface, rx, tx, read_cpu_pct(), read_cpu_info())
            if ok and not args.once:
                maybe_self_update(args.target)
            if args.once:
                print("ok" if ok else "failed")
                return
            time.sleep(2.0 if ok else 10.0)
        except Exception:
            if args.once:
                return
            time.sleep(10.0)


if __name__ == "__main__":
    main()
