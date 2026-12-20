#!/usr/bin/env python3
"""Lifetime totals for Home Net Clock: network bytes + CPU time/cycles/GHz.

Honest-accumulation rules (Andrew, Dec 20 2026):
- Only *observed* deltas count. The first counter seen from a device (or
  after a restart / source change / long gap) is a baseline, never traffic.
- A counter that goes backwards is a reset (reboot/interface change): the
  delta is dropped and the counter re-baselines. The one exception is a
  plausible 32-bit wrap, which is counted at its wrapped value.
- Implausible jumps (faster than MAX_RATE_BPS) are dropped, not counted.
- CPU cycles are *estimated*: busy_fraction x cores x GHz x seconds,
  integrated per 2s tick, and only for ticks where the device actually
  reported cores + GHz. Devices that never report GHz contribute CPU
  time but no cycles -- the coverage counters say so out loud.
- "GHz monitored" is reported two defensible ways, never as a bare sum of
  samples: ghz_seconds_capacity = integral of (cores x GHz) over monitored
  time, and avg_ghz_per_core = that integral / core-seconds monitored.
  Current fleet GHz (sum of cores x GHz right now) is computed by the
  server from live reporters, not stored here.

State persists atomically (tmp file + os.replace) to lifetime.json next to
the server, so totals survive restarts/reboots. No history existed before
this module, so totals start at zero at `started_at` -- stated, not seeded
with invented numbers.
"""

import json
import os
import threading
import time

SCHEMA = 1
MAX_RATE_BPS = 20e9          # 20 Gbit/s ceiling for a plausible home counter delta
MAX_GAP_SEC = 12.0           # longer silence = baseline reset, gap traffic unobserved
MIN_GAP_SEC = 0.2
MAX_TICK_SEC = 10.0          # cap one collector tick's monitored-time credit

_DEVICE_DEFAULTS = {
    "display_name": "",
    "download_bytes": 0,
    "upload_bytes": 0,
    "monitored_seconds": 0.0,        # ticks where this device reported anything
    "cpu_monitored_seconds": 0.0,    # ticks where CPU % was observed
    "cpu_busy_core_seconds": 0.0,    # integral busy_fraction x cores (cores known)
    "cpu_full_device_seconds": 0.0,  # integral busy_fraction (always, cores or not)
    "estimated_cycles": 0.0,         # integral busy x cores x GHz x 1e9 (GHz known)
    "ghz_seconds_capacity": 0.0,     # integral cores x GHz (GHz known)
    "core_seconds_monitored": 0.0,   # integral cores over GHz-known ticks
    "counter_resets": 0,
    "last_cores": None,
    "last_ghz": None,
    "last_ghz_source": None,
    "last_seen": None,
}


def counter_delta(prev, cur, dt):
    """Observed byte delta between two counter reads, or None to re-baseline.

    None means: do not count anything for this interval (first sighting,
    gap too long/short, reset, or implausible jump).
    """
    if prev is None or cur is None or dt is None:
        return None
    if dt < MIN_GAP_SEC or dt > MAX_GAP_SEC:
        return None
    if cur >= prev:
        delta = cur - prev
    elif prev > 2**31 and cur < 2**31:
        delta = (2**32 - prev) + cur  # plausible 32-bit wrap
    else:
        return None  # reset / reboot / interface change
    if delta * 8.0 / dt > MAX_RATE_BPS:
        return None
    return delta


def _clean_cores(value):
    try:
        cores = int(value)
    except (TypeError, ValueError):
        return None
    return cores if 1 <= cores <= 256 else None


def _clean_ghz(value):
    try:
        ghz = float(value)
    except (TypeError, ValueError):
        return None
    if ghz != ghz or ghz <= 0.1 or ghz > 10.0:  # NaN / nonsense
        return None
    return round(ghz, 3)


class LifetimeTotals:
    """Thread-safe accumulator with atomic JSON persistence."""

    def __init__(self, path, now=None):
        self.path = path
        self.lock = threading.Lock()
        self._dirty = False
        self._last_save = 0.0
        self.data = self._load(now if now is not None else time.time())

    # -- persistence -----------------------------------------------------
    def _fresh(self, now):
        return {
            "schema": SCHEMA,
            "started_at": int(now),
            "started_at_iso": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)),
            "last_saved_at": None,
            "monitored_seconds": 0.0,   # wall-clock seconds the collector sampled
            "devices": {},
        }

    def _load(self, now):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("schema") != SCHEMA or not isinstance(data.get("devices"), dict):
                raise ValueError("unknown schema")
            for dev in data["devices"].values():
                for key, default in _DEVICE_DEFAULTS.items():
                    dev.setdefault(key, default)
            return data
        except Exception:
            return self._fresh(now)

    def save(self, force=False, now=None):
        """Atomically persist if dirty (throttled to ~10s unless forced)."""
        now = time.time() if now is None else now
        with self.lock:
            if not self._dirty:
                return False
            if not force and now - self._last_save < 10.0:
                return False
            self.data["last_saved_at"] = int(now)
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, indent=1, sort_keys=True)
                    f.write("\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path)
            except Exception:
                try:
                    os.unlink(tmp)
                except Exception:
                    pass
                return False
            self._dirty = False
            self._last_save = now
            return True

    # -- accumulation ----------------------------------------------------
    def _device(self, key, display_name):
        dev = self.data["devices"].get(key)
        if dev is None:
            dev = dict(_DEVICE_DEFAULTS)
            self.data["devices"][key] = dev
        if display_name:
            dev["display_name"] = display_name
        return dev

    def note_monitored(self, dt):
        """Credit wall-clock monitored time for one collector tick."""
        if dt is None or dt <= 0:
            return
        with self.lock:
            self.data["monitored_seconds"] += min(dt, MAX_TICK_SEC)
            self._dirty = True

    def note_network(self, key, display_name, prev_rx, prev_tx, rx, tx, dt, now=None):
        """Count one observed counter interval. Returns (down, up) counted."""
        down = counter_delta(prev_rx, rx, dt)
        up = counter_delta(prev_tx, tx, dt)
        now = time.time() if now is None else now
        with self.lock:
            dev = self._device(key, display_name)
            dev["last_seen"] = int(now)
            if down is None and up is None and prev_rx is not None and MIN_GAP_SEC <= (dt or 0) <= MAX_GAP_SEC:
                dev["counter_resets"] += 1
            if down:
                dev["download_bytes"] += int(down)
            if up:
                dev["upload_bytes"] += int(up)
            if down is not None or up is not None:
                dev["monitored_seconds"] += min(dt, MAX_TICK_SEC)
            self._dirty = True
        return down or 0, up or 0

    def note_cpu(self, key, display_name, cpu_pct, cores, ghz, ghz_source, dt, now=None):
        """Integrate one CPU observation over dt seconds."""
        if cpu_pct is None or dt is None or dt <= 0:
            return
        dt = min(dt, MAX_TICK_SEC)
        busy = max(0.0, min(100.0, float(cpu_pct))) / 100.0
        cores = _clean_cores(cores)
        ghz = _clean_ghz(ghz)
        now = time.time() if now is None else now
        with self.lock:
            dev = self._device(key, display_name)
            dev["last_seen"] = int(now)
            dev["cpu_monitored_seconds"] += dt
            dev["cpu_full_device_seconds"] += busy * dt
            if cores is not None:
                dev["last_cores"] = cores
                dev["cpu_busy_core_seconds"] += busy * cores * dt
                if ghz is not None:
                    dev["last_ghz"] = ghz
                    dev["last_ghz_source"] = ghz_source
                    dev["estimated_cycles"] += busy * cores * ghz * 1e9 * dt
                    dev["ghz_seconds_capacity"] += cores * ghz * dt
                    dev["core_seconds_monitored"] += cores * dt
            self._dirty = True

    # -- reporting -------------------------------------------------------
    def snapshot(self):
        """Fleet totals + per-device rows, JSON-ready, no IPs/MACs/hostnames
        beyond the friendly display names already shown on the iPad."""
        with self.lock:
            devices = []
            fleet = {
                "download_bytes": 0, "upload_bytes": 0,
                "cpu_monitored_device_seconds": 0.0,
                "cpu_busy_core_seconds": 0.0,
                "cpu_full_device_seconds": 0.0,
                "estimated_cycles": 0.0,
                "ghz_seconds_capacity": 0.0,
                "core_seconds_monitored": 0.0,
                "counter_resets": 0,
            }
            for key in sorted(self.data["devices"]):
                dev = self.data["devices"][key]
                row = {"name": dev["display_name"] or "Unnamed device"}
                for field in ("download_bytes", "upload_bytes", "monitored_seconds",
                              "cpu_monitored_seconds", "cpu_busy_core_seconds",
                              "cpu_full_device_seconds", "estimated_cycles",
                              "ghz_seconds_capacity", "core_seconds_monitored",
                              "counter_resets", "last_cores", "last_ghz",
                              "last_ghz_source", "last_seen"):
                    row[field] = dev[field]
                row["combined_bytes"] = dev["download_bytes"] + dev["upload_bytes"]
                row["avg_ghz_per_core"] = (
                    round(dev["ghz_seconds_capacity"] / dev["core_seconds_monitored"], 3)
                    if dev["core_seconds_monitored"] > 0 else None)
                devices.append(row)
                fleet["download_bytes"] += dev["download_bytes"]
                fleet["upload_bytes"] += dev["upload_bytes"]
                fleet["cpu_monitored_device_seconds"] += dev["cpu_monitored_seconds"]
                fleet["cpu_busy_core_seconds"] += dev["cpu_busy_core_seconds"]
                fleet["cpu_full_device_seconds"] += dev["cpu_full_device_seconds"]
                fleet["estimated_cycles"] += dev["estimated_cycles"]
                fleet["ghz_seconds_capacity"] += dev["ghz_seconds_capacity"]
                fleet["core_seconds_monitored"] += dev["core_seconds_monitored"]
                fleet["counter_resets"] += dev["counter_resets"]
            fleet["combined_bytes"] = fleet["download_bytes"] + fleet["upload_bytes"]
            fleet["avg_ghz_per_core"] = (
                round(fleet["ghz_seconds_capacity"] / fleet["core_seconds_monitored"], 3)
                if fleet["core_seconds_monitored"] > 0 else None)
            # Coverage honesty: which devices have CPU time but no GHz, so
            # their cycles are missing from the estimate rather than faked.
            fleet["devices_with_cycles"] = sum(1 for d in devices if d["estimated_cycles"] > 0)
            fleet["devices_with_cpu_time"] = sum(1 for d in devices if d["cpu_monitored_seconds"] > 0)
            fleet["devices_with_traffic"] = sum(1 for d in devices if d["combined_bytes"] > 0)
            return {
                "schema": SCHEMA,
                "started_at": self.data["started_at"],
                "started_at_iso": self.data["started_at_iso"],
                "last_saved_at": self.data["last_saved_at"],
                "monitored_seconds": round(self.data["monitored_seconds"], 1),
                "fleet": fleet,
                "devices": devices,
                "method": (
                    "Network: sum of observed per-device counter deltas only "
                    "(first sighting/gap/reset = baseline, nothing invented). "
                    "CPU cycles estimated as busy fraction x cores x GHz x "
                    "seconds, integrated every 2s, only where cores+GHz were "
                    "reported. GHz monitored = integral of cores x GHz over "
                    "time (GHz-seconds of capacity); avg GHz/core = that "
                    "integral divided by core-seconds monitored."
                ),
            }
