#!/usr/bin/env python3
"""Home NetClock dashboard server: Analog Clock + GLPI-Devices-Only Network Telemetry."""

import calendar
import glob
import concurrent.futures
import json
import math
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lifetime import LifetimeTotals  # noqa: E402

HOST = "0.0.0.0"
PORT = 8104
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_PATH = os.path.join(BASE_DIR, "index.html")
REPORTER_PATH = os.path.join(BASE_DIR, "reporter.py")
PS1_REPORTER_PATH = os.path.join(BASE_DIR, "reporter.ps1")
GLPI_ENV_PATH = "/home/avanek/glpi-inventory/.env"
VERSION_PATH = os.path.join(BASE_DIR, "VERSION")

# Lifetime totals (v1.3.0): observed network bytes + CPU time/cycles/GHz,
# persisted atomically in lifetime.json (gitignored) so they survive
# restarts. Started from zero Dec 20, 2026 -- no prior history existed
# to seed from, and none was invented. See lifetime.py for the rules.
LIFETIME = LifetimeTotals(os.path.join(BASE_DIR, "lifetime.json"))


def app_version():
    try:
        with open(VERSION_PATH, encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return None

# Display/DNS name for the NUC itself: read the live hostname at startup
# so a future rename can never stale it again (was the hardcoded nucWOL2-0--HDD).
NUC_NAME = socket.gethostname() or "nucWOL3-SSD"

# Auto theme follows real sunrise/sunset for Hudsonville, MI, computed
# on-device (Almanac for Computers algorithm) — no network, no extra deps.
# This replaces the old fixed client-side 07:00/19:00 clock rule, which
# drifted badly against Michigan daylight (e.g. light mode from 07:00 on
# Dec 4 when sunrise is 07:57; in summer it went dark hours before sunset).
DISPLAY_LAT = 42.87
DISPLAY_LON = -85.86  # degrees, west negative

_sun_cache = {"date": None, "sunrise": None, "sunset": None}


def _sun_utc_hours(for_date, is_sunrise):
    """UTC hour (float) of sunrise/sunset on a date at DISPLAY_LAT/LON."""
    n = for_date.timetuple().tm_yday
    lng_hour = DISPLAY_LON / 15.0
    t = n + (((6.0 if is_sunrise else 18.0) - lng_hour) / 24.0)
    mean_anom = (0.9856 * t) - 3.289
    true_long = mean_anom + (1.916 * math.sin(math.radians(mean_anom))) \
        + (0.020 * math.sin(math.radians(2.0 * mean_anom))) + 282.634
    true_long %= 360.0
    right_asc = math.degrees(math.atan(0.91764 * math.tan(math.radians(true_long))))
    right_asc %= 360.0
    right_asc += (math.floor(true_long / 90.0) * 90.0) \
        - (math.floor(right_asc / 90.0) * 90.0)
    right_asc /= 15.0
    sin_dec = 0.39782 * math.sin(math.radians(true_long))
    cos_dec = math.cos(math.asin(sin_dec))
    cos_h = (math.cos(math.radians(90.833))
             - (sin_dec * math.sin(math.radians(DISPLAY_LAT)))) \
        / (cos_dec * math.cos(math.radians(DISPLAY_LAT)))
    if cos_h > 1.0 or cos_h < -1.0:
        return None  # sun never rises/sets that day (impossible in Michigan)
    if is_sunrise:
        hour_angle = 360.0 - math.degrees(math.acos(cos_h))
    else:
        hour_angle = math.degrees(math.acos(cos_h))
    hour_angle /= 15.0
    local_mean_time = hour_angle + right_asc - (0.06571 * t) - 6.622
    return (local_mean_time - lng_hour) % 24.0


def sun_times_local(for_date=None):
    """(sunrise, sunset) as epoch seconds for a local date; cached per day.

    Events are computed in UTC and kept as epochs, and all comparisons use
    epochs, so DST is handled entirely by the C library's localtime (the
    same rules `date` uses) with no tz-database dependency in Python.
    """
    if for_date is None:
        lt = time.localtime()
        for_date = datetime(lt.tm_year, lt.tm_mon, lt.tm_mday).date()
    if _sun_cache["date"] == for_date:
        return _sun_cache["sunrise"], _sun_cache["sunset"]
    midnight_utc = calendar.timegm((for_date.year, for_date.month,
                                    for_date.day, 0, 0, 0, 0, 0, 0))
    rise_h = _sun_utc_hours(for_date, True)
    set_h = _sun_utc_hours(for_date, False)
    sunrise = _event_on_local_date(midnight_utc, rise_h, for_date)
    sunset = _event_on_local_date(midnight_utc, set_h, for_date)
    _sun_cache.update({"date": for_date, "sunrise": sunrise, "sunset": sunset})
    return sunrise, sunset


def _event_on_local_date(midnight_utc, utc_hours, for_date):
    """Epoch of a sun event; the UTC clock time may belong to an adjacent
    UTC date (e.g. a Michigan summer sunset is ~01:25 UTC the next day),
    so nudge by whole days until the event lands on the local date."""
    if utc_hours is None:
        return None
    epoch = midnight_utc + utc_hours * 3600.0
    for _ in range(2):
        lt = time.localtime(epoch)
        local_date = datetime(lt.tm_year, lt.tm_mon, lt.tm_mday).date()
        if local_date == for_date:
            return epoch
        epoch += 86400.0 if local_date < for_date else -86400.0
    return epoch


def auto_dark_now(now_epoch=None):
    """True when the sun is down in Hudsonville at the given moment."""
    if now_epoch is None:
        now_epoch = time.time()
    lt = time.localtime(now_epoch)
    for_date = datetime(lt.tm_year, lt.tm_mon, lt.tm_mday).date()
    sunrise, sunset = sun_times_local(for_date)
    if sunrise is None or sunset is None:
        return lt.tm_hour >= 19 or lt.tm_hour < 7  # unreachable in MI; old rule as floor
    return now_epoch < sunrise or now_epoch >= sunset


def _fmt_sun_time(epoch):
    if epoch is None:
        return None
    return time.strftime("%I:%M %p", time.localtime(epoch)).lstrip("0")

def ui_version_from_index():
    """UI version declared by index.html itself.

    Single source of truth: the page and the API can never disagree
    again. On Dec 19, 2026 the server hardcoded "7" while the shipped
    page still said "6", so every stats poll triggered a reload before
    the theme or device names rendered -- bright light-theme flashes
    before sunrise and "Loading devices..." forever.
    """
    try:
        with open(INDEX_PATH, "r", encoding="utf-8") as f:
            m = re.search(r'var UI_VERSION = "([^"]+)"', f.read())
        if m:
            return m.group(1)
    except Exception:
        pass
    return "8"


POLL_INTERVAL = 2.0
HISTORY_LEN = 45  # 90 seconds at 2s intervals for stretched-out live graph
REMOTE_STALE_SEC = 10.0

STATE_LOCK = threading.Lock()
HISTORY = deque(maxlen=HISTORY_LEN)
REMOTE_DEVICES = {}
NODE_EXPORTER_STATE = {}

STATE = {
    "ui_version": ui_version_from_index(),
    "updated_at": None,
    "sunrise": None,
    "sunset": None,
    "auto_dark": False,
    "glpi_down_mbps": 0.0,
    "glpi_up_mbps": 0.0,
    "nuc_down_mbps": 0.0,
    "nuc_up_mbps": 0.0,
    "peak_glpi_down_mbps": 0.0,
    "peak_glpi_up_mbps": 0.0,
    "glpi_total_mbps": 0.0,
    "peak_glpi_total_mbps": 0.0,
    "cpu_total_pct": None,
    "cpu_reporting_count": 0,
    "poll_interval_sec": 2.0,
    "reporting_count": 1,
    "glpi_computers": 0,
    "glpi_lan_live": 0,
    "dns_queries_15m": 0,
    "dns_blocked_15m": 0,
    "devices": [],
    "history": [],
    "version": None,
    "lifetime": None,
}

GLPI_CACHE = {
    "ts": 0.0,
    "ip_map": {},
    "mac_map": {},
    "computers": 0,
    "glpi_lan_live": 0,
    "reachable_lan_ips": [],
    "all_computers": [],
}
ADGUARD_CACHE = {
    "ts": 0.0,
    "queries_15m": 0,
    "blocked_15m": 0,
    "per_name": {},
}


def read_eth0_bytes():
    """Read raw rx and tx byte counters from NUC eth0 sysfs."""
    with open("/sys/class/net/eth0/statistics/rx_bytes", "r", encoding="utf-8") as f:
        rx = int(f.read().strip())
    with open("/sys/class/net/eth0/statistics/tx_bytes", "r", encoding="utf-8") as f:
        tx = int(f.read().strip())
    return rx, tx


_NUC_CPU_PREV = {"total": None, "idle": None}


def parse_cpu_stat_line(line):
    """(total_jiffies, idle_jiffies) from a /proc/stat aggregate cpu line."""
    parts = line.split()
    if not parts or parts[0] != "cpu":
        return None
    vals = [int(x) for x in parts[1:]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)  # idle + iowait
    return sum(vals), idle


def cpu_pct_from_deltas(prev_total, prev_idle, total, idle):
    if prev_total is None or total <= prev_total:
        return None
    busy = (total - prev_total) - (idle - prev_idle)
    return round(max(0.0, min(100.0, 100.0 * busy / (total - prev_total))), 1)


def read_nuc_cpu_pct():
    """NUC CPU % since the previous collector tick (2s), via /proc/stat."""
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            parsed = parse_cpu_stat_line(f.readline())
    except Exception:
        return None
    if not parsed:
        return None
    total, idle = parsed
    pct = cpu_pct_from_deltas(_NUC_CPU_PREV["total"], _NUC_CPU_PREV["idle"], total, idle)
    _NUC_CPU_PREV["total"], _NUC_CPU_PREV["idle"] = total, idle
    return pct


def read_local_cpu_info():
    """(cores, ghz, ghz_source) for the NUC itself; ghz None if unknown."""
    cores = os.cpu_count()
    ghz, source = None, None
    try:
        freqs = []
        for path in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq"):
            with open(path, encoding="utf-8") as f:
                freqs.append(int(f.read().strip()))
        if freqs:
            ghz = round(sum(freqs) / len(freqs) / 1e6, 3)  # kHz -> GHz
            source = "cpufreq scaling_cur_freq"
    except Exception:
        pass
    if ghz is None:
        try:
            mhz = []
            with open("/proc/cpuinfo", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("cpu MHz"):
                        mhz.append(float(line.split(":", 1)[1]))
            if mhz:
                ghz = round(sum(mhz) / len(mhz) / 1000.0, 3)
                source = "/proc/cpuinfo MHz"
        except Exception:
            pass
    return cores, ghz, source


def clean_cpu_pct(value):
    try:
        pct = float(value)
    except (TypeError, ValueError):
        return None
    if pct != pct or pct < 0:  # NaN / negative
        return None
    return round(min(100.0, pct), 1)


def read_glpi_password():
    """Read GLPI_DB_PASSWORD from GLPI .env file."""
    if not os.path.exists(GLPI_ENV_PATH):
        return ""
    with open(GLPI_ENV_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line.startswith(("GLPI_DB_PASSWORD=", "DB_PASSWORD=")):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


FRIENDLY_NAMES = {
    "nucWOL3-SSD": "Andrew\u2019s ByteSpeed NUC",
    "avanek-HP-Laptop-15-db0xxx": "Andrew\u2019s HP 15",
    "andrews2011alpinemac": "Andrew\u2019s 2011 MacBook Pro",
    "FREEHPGAMER": "Andrew\u2019s HP Fury G8",
    "The Macsimal Computing Experience": "Andrew\u2019s M1 MacBook Air",
    "avanek-Lenovo-Yoga-2-11": "Andrew\u2019s Lenovo Yoga 2",
}
# Reporter hostnames that must land on one specific GLPI pill even when
# GLPI/ARP maps their IP to a shared name (both Slax boxes are "slax" in
# GLPI, so an IP-mapped Inspiron report would light up the OptiPlex too).
REPORTER_ALIASES = {
    "inspiron-3668": "Andrew\u2019s Dell Inspiron 3668",
    # Dan PC (OptiPlex 9020, Fedora on SSD since Dec 20 2026) reports as
    # dan-pc-optiplex-9020; GLPI calls it "fedora" since the Dec 20 agent
    # inventory, and friendly_name maps fedora+OptiPlex to this same pill.
    "dan-pc-optiplex-9020": "Andrew\u2019s Dell OptiPlex 9020",
}
def friendly_name(name, model):
    if name in REPORTER_ALIASES:
        return REPORTER_ALIASES[name]
    if (name or "").startswith("Andrew\u2019s "):
        return name
    if name in ("slax", "fedora") and "OptiPlex" in (model or ""):
        return "Andrew\u2019s Dell OptiPlex 9020"
    if name == "slax" and "Inspiron" in (model or ""):
        return "Andrew\u2019s Dell Inspiron 3668"
    if name in FRIENDLY_NAMES:
        return FRIENDLY_NAMES[name]
    label = (model or name or "Device").strip()
    for junk in (" Mobile Workstation PC", " (i440FX + PIIX, 1996)"):
        label = label.replace(junk, "")
    return ("Andrew\u2019s " + label)[:28]

# Physical devices only: VMs must not appear on the iPad display (Andrew, Dec 20 2026),
# even if a VM agent re-inventories itself into GLPI.
VM_EXCLUDE_SQL = (
    " AND LOWER(IFNULL(t.name,'')) NOT IN ('qemu','virtualbox','vmware','hyper-v')"
    " AND LOWER(IFNULL(m.name,'')) NOT IN ('virtualbox','vmware20,1','virtual machine',"
    "'google compute engine','standard pc (i440fx + piix, 1996)')"
    " AND c.name NOT IN ('kali','Virtual-Mac-Test','VM-TEST','fah-linux','fah-cpu-8') "
)
VM_REPORTING_NAMES = {"kali", "Virtual-Mac-Test", "VM-TEST", "fah-linux", "fah-cpu-8"}

def refresh_glpi_and_arp():
    """Refresh GLPI computer IP/MAC maps and GLPI-only reachable LAN count."""
    now = time.time()
    if now - GLPI_CACHE["ts"] < 45.0:
        return
    GLPI_CACHE["ts"] = now

    ip_map = dict(GLPI_CACHE["ip_map"])
    mac_map = dict(GLPI_CACHE["mac_map"])
    computers = GLPI_CACHE["computers"]

    try:
        db_pw = read_glpi_password()
        if db_pw:
            ip_sql = (
                "SELECT c.name, ip.name "
                "FROM glpi_computers c "
                "LEFT JOIN glpi_computermodels m ON m.id=c.computermodels_id "
                "LEFT JOIN glpi_computertypes t ON t.id=c.computertypes_id "
                "JOIN glpi_networkports np ON np.items_id=c.id AND np.itemtype='Computer' "
                "JOIN glpi_networknames nn ON nn.items_id=np.id AND nn.itemtype='NetworkPort' "
                "JOIN glpi_ipaddresses ip ON ip.items_id=nn.id AND ip.itemtype='NetworkName' "
                "WHERE c.is_deleted=0 AND ip.name NOT LIKE '%:%' " + VM_EXCLUDE_SQL +
                "ORDER BY c.date_mod ASC;"
            )
            res = subprocess.run(
                ["docker", "exec", "glpi-db", "mariadb", "-N", "-B", "-uglpi", f"-p{db_pw}", "glpi", "-e", ip_sql],
                capture_output=True,
                text=True,
                timeout=4,
            )
            if res.returncode == 0:
                new_ip_map = {}
                for line in res.stdout.splitlines():
                    parts = line.split("\t")
                    if len(parts) == 2:
                        cname, ip = parts[0].strip(), parts[1].strip()
                        if cname and ip and not ip.startswith(("127.", "172.17.", "172.18.", "172.19.", "10.0.2.")):
                            new_ip_map[ip] = cname
                if new_ip_map:
                    ip_map = new_ip_map

            mac_sql = (
                "SELECT c.name, LOWER(np.mac) "
                "FROM glpi_computers c "
                "LEFT JOIN glpi_computermodels m ON m.id=c.computermodels_id "
                "LEFT JOIN glpi_computertypes t ON t.id=c.computertypes_id "
                "JOIN glpi_networkports np ON np.items_id=c.id AND np.itemtype='Computer' "
                "WHERE c.is_deleted=0 AND np.mac IS NOT NULL AND np.mac != '' AND np.mac != '00:00:00:00:00:00' " + VM_EXCLUDE_SQL +
                "ORDER BY c.date_mod ASC;"
            )
            mres = subprocess.run(
                ["docker", "exec", "glpi-db", "mariadb", "-N", "-B", "-uglpi", f"-p{db_pw}", "glpi", "-e", mac_sql],
                capture_output=True,
                text=True,
                timeout=4,
            )
            if mres.returncode == 0:
                new_mac_map = {}
                for line in mres.stdout.splitlines():
                    parts = line.split("\t")
                    if len(parts) == 2:
                        cname, mac = parts[0].strip(), parts[1].strip().lower()
                        if cname and mac:
                            new_mac_map[mac] = cname
                if new_mac_map:
                    mac_map = new_mac_map

            cnt_res = subprocess.run(
                [
                    "docker", "exec", "glpi-db", "mariadb", "-N", "-B", "-uglpi", f"-p{db_pw}", "glpi",
                    "-e", "SELECT COUNT(*) FROM glpi_computers c LEFT JOIN glpi_computermodels m ON m.id=c.computermodels_id LEFT JOIN glpi_computertypes t ON t.id=c.computertypes_id WHERE c.is_deleted=0" + VM_EXCLUDE_SQL + ";",
                ],
                capture_output=True,
                text=True,
                timeout=4,
            )
            if cnt_res.returncode == 0 and cnt_res.stdout.strip().isdigit():
                computers = int(cnt_res.stdout.strip())
            all_sql = ("SELECT c.name, IFNULL(m.name,'') FROM glpi_computers c "
                       "LEFT JOIN glpi_computermodels m ON m.id=c.computermodels_id "
                       "LEFT JOIN glpi_computertypes t ON t.id=c.computertypes_id "
                       "WHERE c.is_deleted=0" + VM_EXCLUDE_SQL + "ORDER BY c.id ASC;")
            all_res = subprocess.run(
                ["docker", "exec", "glpi-db", "mariadb", "-N", "-B", "-uglpi", f"-p{db_pw}", "glpi", "-e", all_sql],
                capture_output=True, text=True, timeout=4)
            if all_res.returncode == 0:
                rows=[]
                for line in all_res.stdout.splitlines():
                    parts=line.split("\t")
                    if parts and parts[0].strip():
                        rows.append({"name": parts[0].strip(), "model": parts[1].strip() if len(parts)>1 else ""})
                if rows:
                    GLPI_CACHE["all_computers"]=rows
                    computers=len(rows)
    except Exception:
        pass

    live_glpi_names = {NUC_NAME}
    reachable_lan_ips = []
    try:
        neigh = subprocess.run(["ip", "-4", "neigh", "show", "dev", "eth0"], capture_output=True, text=True, timeout=2)
        if neigh.returncode == 0:
            for line in neigh.stdout.splitlines():
                if not any(st in line for st in ("REACHABLE", "DELAY", "PROBE")):
                    continue
                tokens = line.split()
                ip = tokens[0] if tokens else ""
                mac = ""
                if "lladdr" in tokens:
                    idx = tokens.index("lladdr")
                    if idx + 1 < len(tokens):
                        mac = tokens[idx + 1].lower()
                cname = ip_map.get(ip) or mac_map.get(mac)
                if cname:
                    live_glpi_names.add(cname)
                    if ip.startswith("192.168.0.") and ip not in ("192.168.0.201", "192.168.0.202"):
                        ip_map[ip] = cname
                        reachable_lan_ips.append((ip, cname))
    except Exception:
        pass

    GLPI_CACHE["ip_map"] = ip_map
    GLPI_CACHE["mac_map"] = mac_map
    GLPI_CACHE["computers"] = computers
    GLPI_CACHE["glpi_lan_live"] = len(live_glpi_names)
    GLPI_CACHE["live_names"] = live_glpi_names
    GLPI_CACHE["reachable_lan_ips"] = reachable_lan_ips


def refresh_adguard(ip_map):
    """Aggregate last 15m of AdGuard DNS queries strictly for GLPI-tracked IPs."""
    now = time.time()
    if now - ADGUARD_CACHE["ts"] < 15.0:
        return
    ADGUARD_CACHE["ts"] = now

    cutoff = now - 900.0
    total_q = 0
    blocked_q = 0
    per_name = {}

    try:
        res = subprocess.run(
            ["docker", "exec", "adguardhome", "tail", "-c", "262144", "/opt/adguardhome/work/data/querylog.json"],
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=10,
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except Exception:
                    continue
                client_ip = entry.get("IP", "").strip()
                cname = ip_map.get(client_ip)
                if not cname:
                    continue
                ts_str = entry.get("T", "")
                if not ts_str:
                    continue
                try:
                    clean_ts = ts_str.rstrip("Z")
                    if "." in clean_ts:
                        head, frac = clean_ts.split(".", 1)
                        clean_ts = head + "." + frac[:6]
                    dt = datetime.fromisoformat(clean_ts).replace(tzinfo=timezone.utc)
                    epoch = dt.timestamp()
                except Exception:
                    continue
                if epoch < cutoff:
                    continue

                total_q += 1
                result_obj = entry.get("Result") or {}
                is_filtered = bool(result_obj.get("IsFiltered")) or str(result_obj.get("Reason", "")).startswith("Filtered")
                if is_filtered:
                    blocked_q += 1

                rec = per_name.get(cname)
                if rec is None:
                    per_name[cname] = {"queries": 1, "blocked": 1 if is_filtered else 0, "last_epoch": epoch}
                else:
                    rec["queries"] += 1
                    if is_filtered:
                        rec["blocked"] += 1
                    if epoch > rec["last_epoch"]:
                        rec["last_epoch"] = epoch
    except Exception:
        return

    ADGUARD_CACHE["queries_15m"] = total_q
    ADGUARD_CACHE["blocked_15m"] = blocked_q
    ADGUARD_CACHE["per_name"] = per_name


def scrape_node_exporter_target(ip, cname):
    """Attempt quick scrape of Prometheus node_exporter :9100 on a reachable GLPI LAN host."""
    url = f"http://{ip}:9100/metrics"
    try:
        with urllib.request.urlopen(url, timeout=0.45) as resp:
            text = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return None

    rx_total = 0
    tx_total = 0
    cpu_total = 0.0
    cpu_idle = 0.0
    found = False
    rx_pat = re.compile(r'^node_network_receive_bytes_total\{[^}]*device="([^"]+)"[^}]*\}\s+([0-9eE.+_-]+)')
    tx_pat = re.compile(r'^node_network_transmit_bytes_total\{[^}]*device="([^"]+)"[^}]*\}\s+([0-9eE.+_-]+)')
    skip_ifaces = ("lo", "docker0", "tailscale0", "utun", "awdl", "llw")

    cpu_pat = re.compile(r'^node_cpu_seconds_total\{[^}]*mode="([^"]+)"[^}]*\}\s+([0-9eE.+_-]+)')
    cpu_label_pat = re.compile(r'cpu="([^"]+)"')
    freq_pat = re.compile(r'^node_cpu_(?:scaling_)?frequency_(?:hertz|max_hertz)\{[^}]*\}\s+([0-9eE.+_-]+)')
    cpu_labels = set()
    freqs_hz = []
    for line in text.splitlines():
        fm = freq_pat.match(line)
        if fm:
            try:
                freqs_hz.append(float(fm.group(1)))
            except ValueError:
                pass
            continue
        cm = cpu_pat.match(line)
        if cm:
            lm = cpu_label_pat.search(line)
            if lm:
                cpu_labels.add(lm.group(1))
            cpu_total += float(cm.group(2))
            if cm.group(1) in ("idle", "iowait"):
                cpu_idle += float(cm.group(2))
            continue
        m = rx_pat.match(line)
        if m:
            dev = m.group(1)
            if not dev.startswith(skip_ifaces) and not dev.startswith(("br-", "veth", "virbr")):
                rx_total += int(float(m.group(2)))
                found = True
            continue
        m = tx_pat.match(line)
        if m:
            dev = m.group(1)
            if not dev.startswith(skip_ifaces) and not dev.startswith(("br-", "veth", "virbr")):
                tx_total += int(float(m.group(2)))
                found = True

    if not found:
        return None
    cores = len(cpu_labels) or None
    ghz = round(sum(freqs_hz) / len(freqs_hz) / 1e9, 3) if freqs_hz else None
    return (cname, ip, rx_total, tx_total, cpu_total, cpu_idle, cores, ghz)


def poll_node_exporters(reachable_lan_ips, active_push_names):
    """Poll :9100/metrics on reachable GLPI LAN devices not already pushing via /api/report."""
    targets = [(ip, cname) for ip, cname in reachable_lan_ips if cname not in active_push_names]
    if not targets:
        return

    now = time.time()
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(targets))) as pool:
        futs = [pool.submit(scrape_node_exporter_target, ip, cname) for ip, cname in targets]
        for fut in concurrent.futures.as_completed(futs):
            res = fut.result()
            if res is not None:
                results.append(res)

    with STATE_LOCK:
        for cname, ip, rx, tx, cpu_total, cpu_idle, cores, ghz in results:
            rec = NODE_EXPORTER_STATE.get(cname)
            if rec is None:
                NODE_EXPORTER_STATE[cname] = {
                    "name": cname,
                    "ip": ip,
                    "prev_rx": rx,
                    "prev_tx": tx,
                    "prev_ts": now,
                    "down_mbps": 0.0,
                    "up_mbps": 0.0,
                    "cpu_pct": None,
                    "prev_cpu_total": cpu_total,
                    "prev_cpu_idle": cpu_idle,
                    "last_seen": now,
                    "source": "node_exporter",
                    "cpu_cores": cores,
                    "cpu_ghz": ghz,
                    "cpu_ghz_source": "node_exporter frequency" if ghz else None,
                }
            else:
                dt = now - rec["prev_ts"]
                if 0.2 <= dt <= 12.0 and rx >= rec["prev_rx"] and tx >= rec["prev_tx"]:
                    rec["down_mbps"] = round(((rx - rec["prev_rx"]) * 8.0) / (dt * 1e6), 2)
                    rec["up_mbps"] = round(((tx - rec["prev_tx"]) * 8.0) / (dt * 1e6), 2)
                else:
                    rec["down_mbps"] = 0.0
                    rec["up_mbps"] = 0.0
                if cpu_total > rec.get("prev_cpu_total", 0):
                    rec["cpu_pct"] = cpu_pct_from_deltas(
                        rec.get("prev_cpu_total"), rec.get("prev_cpu_idle", 0),
                        cpu_total, cpu_idle)
                rec["prev_cpu_total"] = cpu_total
                rec["prev_cpu_idle"] = cpu_idle
                if cname not in VM_REPORTING_NAMES:
                    LIFETIME.note_network(
                        cname, None if cname == "slax" else friendly_name(cname, ""),
                        rec["prev_rx"], rec["prev_tx"], rx, tx, dt, now=now)
                rec["prev_rx"] = rx
                rec["prev_tx"] = tx
                rec["prev_ts"] = now
                rec["last_seen"] = now
                rec["ip"] = ip
                if cores:
                    rec["cpu_cores"] = cores
                if ghz:
                    rec["cpu_ghz"] = ghz
                    rec["cpu_ghz_source"] = "node_exporter frequency"


def handle_remote_report(payload, remote_ip):
    """Record a byte-counter report from a GLPI device running reporter.py."""
    raw_host = str(payload.get("host", "")).strip()
    if not raw_host:
        return False

    rx = payload.get("rx_bytes")
    tx = payload.get("tx_bytes")
    if rx is None or tx is None:
        return False
    try:
        rx = int(rx)
        tx = int(tx)
    except Exception:
        return False

    cname = REPORTER_ALIASES.get(raw_host) or GLPI_CACHE["ip_map"].get(remote_ip) or raw_host
    cpu_pct = clean_cpu_pct(payload.get("cpu_pct"))
    cpu_cores = payload.get("cpu_cores")
    cpu_ghz = payload.get("cpu_ghz")
    cpu_ghz_source = str(payload.get("cpu_ghz_source") or "")[:60] or None
    now = time.time()

    with STATE_LOCK:
        rec = REMOTE_DEVICES.get(cname)
        if rec is None:
            REMOTE_DEVICES[cname] = {
                "name": cname,
                "ip": remote_ip,
                "iface": str(payload.get("iface", "")),
                "prev_rx": rx,
                "prev_tx": tx,
                "prev_ts": now,
                "down_mbps": 0.0,
                "up_mbps": 0.0,
                "cpu_pct": cpu_pct,
                "last_seen": now,
                "source": "reporter",
                "cpu_cores": cpu_cores,
                "cpu_ghz": cpu_ghz,
                "cpu_ghz_source": cpu_ghz_source,
            }
        else:
            dt = now - rec["prev_ts"]
            if 0.2 <= dt <= 12.0 and rx >= rec["prev_rx"] and tx >= rec["prev_tx"]:
                rec["down_mbps"] = round(((rx - rec["prev_rx"]) * 8.0) / (dt * 1e6), 2)
                rec["up_mbps"] = round(((tx - rec["prev_tx"]) * 8.0) / (dt * 1e6), 2)
            else:
                rec["down_mbps"] = 0.0
                rec["up_mbps"] = 0.0
            if cpu_pct is not None:
                rec["cpu_pct"] = cpu_pct
            if cpu_cores is not None:
                rec["cpu_cores"] = cpu_cores
            if cpu_ghz is not None:
                rec["cpu_ghz"] = cpu_ghz
                rec["cpu_ghz_source"] = cpu_ghz_source
            if cname not in VM_REPORTING_NAMES:
                LIFETIME.note_network(
                    cname, None if cname == "slax" else friendly_name(cname, ""),
                    rec["prev_rx"], rec["prev_tx"], rx, tx, dt, now=now)
            rec["prev_rx"] = rx
            rec["prev_tx"] = tx
            rec["prev_ts"] = now
            rec["last_seen"] = now
            rec["ip"] = remote_ip
    return True


def metadata_loop():
    """Background loop for GLPI inventory, ARP neighbors, and AdGuard DNS."""
    while True:
        refresh_glpi_and_arp()
        refresh_adguard(GLPI_CACHE["ip_map"])
        time.sleep(5.0)


def collector_loop():
    """Background 2s loop summing NUC eth0 + active reporting GLPI devices."""
    prev_nuc_rx = None
    prev_nuc_tx = None
    prev_ts = None
    prev_tick_ts = None

    while True:
        loop_start = time.time()

        try:
            nuc_rx, nuc_tx = read_eth0_bytes()
        except Exception:
            nuc_rx, nuc_tx = None, None

        now = time.time()
        nuc_down_mbps = 0.0
        nuc_up_mbps = 0.0

        if prev_ts is not None and nuc_rx is not None and prev_nuc_rx is not None:
            dt = max(0.2, now - prev_ts)
            if nuc_rx >= prev_nuc_rx and nuc_tx >= prev_nuc_tx:
                nuc_down_mbps = round(((nuc_rx - prev_nuc_rx) * 8.0) / (dt * 1e6), 2)
                nuc_up_mbps = round(((nuc_tx - prev_nuc_tx) * 8.0) / (dt * 1e6), 2)

        tick_dt = (now - prev_tick_ts) if prev_tick_ts is not None else None
        prev_tick_ts = now
        if tick_dt is not None:
            LIFETIME.note_monitored(tick_dt)
            if nuc_rx is not None and prev_nuc_rx is not None:
                LIFETIME.note_network(
                    NUC_NAME, friendly_name(NUC_NAME, ""),
                    prev_nuc_rx, prev_nuc_tx, nuc_rx, nuc_tx, tick_dt, now=now)
        if nuc_rx is not None:
            prev_nuc_rx = nuc_rx
            prev_nuc_tx = nuc_tx
        prev_ts = now
        nuc_cpu_pct = read_nuc_cpu_pct()
        nuc_cores, nuc_ghz, nuc_ghz_source = read_local_cpu_info()

        with STATE_LOCK:
            active_push = {
                name: dict(rec)
                for name, rec in REMOTE_DEVICES.items()
                if now - rec["last_seen"] <= REMOTE_STALE_SEC
            }

        poll_node_exporters(GLPI_CACHE["reachable_lan_ips"], set(active_push.keys()))

        with STATE_LOCK:
            active_ne = {
                name: dict(rec)
                for name, rec in NODE_EXPORTER_STATE.items()
                if name not in active_push and now - rec["last_seen"] <= REMOTE_STALE_SEC
            }

            combined_remote = {}
            combined_remote.update(active_ne)
            combined_remote.update(active_push)

            glpi_down = round(nuc_down_mbps + sum(d["down_mbps"] for d in combined_remote.values()), 2)
            glpi_up = round(nuc_up_mbps + sum(d["up_mbps"] for d in combined_remote.values()), 2)

            glpi_total = round(glpi_down + glpi_up, 2)

            adguard_names = ADGUARD_CACHE["per_name"]
            # All GLPI devices, fixed GLPI-id order, always visible.
            device_rows = []
            all_computers = GLPI_CACHE.get("all_computers") or [{"name": NUC_NAME, "model": ""}]
            for comp in all_computers:
                name = comp["name"]; model = comp.get("model", "")
                if name == NUC_NAME:
                    down, up, reporting, ago = nuc_down_mbps, nuc_up_mbps, True, 0
                    cpu_pct = nuc_cpu_pct
                elif name in combined_remote or friendly_name(name, model) in combined_remote:
                    rec = combined_remote.get(name) or combined_remote[friendly_name(name, model)]
                    down, up, reporting = rec["down_mbps"], rec["up_mbps"], True
                    cpu_pct = rec.get("cpu_pct")
                    ago = max(0, int(now - rec["last_seen"]))
                else:
                    down, up, ago, cpu_pct = None, None, None, None
                    reporting = name in GLPI_CACHE.get("live_names", set())
                dns = adguard_names.get(name, {})
                device_rows.append({
                    "name": friendly_name(name, model),
                    "down_mbps": down, "up_mbps": up, "cpu_pct": cpu_pct,
                    "queries": dns.get("queries", 0),
                    "reporting": reporting, "ago_sec": ago,
                })
            # Reporting hosts not yet in GLPI still show, appended in name order.
            known = {c["name"] for c in all_computers}
            known |= {friendly_name(c["name"], c.get("model", "")) for c in all_computers}
            for name in sorted(combined_remote):
                if name in known or name in VM_REPORTING_NAMES:
                    continue
                rec = combined_remote[name]
                device_rows.append({
                    "name": friendly_name(name, ""), "down_mbps": rec["down_mbps"],
                    "up_mbps": rec["up_mbps"], "cpu_pct": rec.get("cpu_pct"),
                    "queries": 0, "reporting": True,
                    "ago_sec": max(0, int(now - rec["last_seen"])),
                })

            cpu_by_name = {d["name"]: d["cpu_pct"] for d in device_rows
                           if d.get("cpu_pct") is not None}
            cpu_total_pct = (round(sum(cpu_by_name.values()) / len(cpu_by_name), 1)
                             if cpu_by_name else None)

            # Lifetime CPU integration: only fresh observations count.
            # A reporter silent >4s stops accruing (its last % is stale,
            # not evidence), and offline devices accrue nothing at all.
            fleet_ghz_now = 0.0
            fleet_ghz_devices = 0
            if tick_dt is not None and nuc_cpu_pct is not None:
                LIFETIME.note_cpu(NUC_NAME, friendly_name(NUC_NAME, ""),
                                  nuc_cpu_pct, nuc_cores, nuc_ghz,
                                  nuc_ghz_source, tick_dt, now=now)
            if nuc_cores and nuc_ghz:
                fleet_ghz_now += nuc_cores * nuc_ghz
                fleet_ghz_devices += 1
            model_by_name = {c["name"]: c.get("model", "") for c in all_computers}
            for name, rec in combined_remote.items():
                if name in VM_REPORTING_NAMES:
                    continue
                if now - rec["last_seen"] > 4.0:
                    continue
                cores = rec.get("cpu_cores")
                ghz = rec.get("cpu_ghz")
                if tick_dt is not None and rec.get("cpu_pct") is not None:
                    LIFETIME.note_cpu(
                        name, friendly_name(name, model_by_name.get(name, "")),
                        rec["cpu_pct"], cores, ghz,
                        rec.get("cpu_ghz_source"), tick_dt, now=now)
                try:
                    if cores and ghz:
                        fleet_ghz_now += int(cores) * float(ghz)
                        fleet_ghz_devices += 1
                except (TypeError, ValueError):
                    pass
            lifetime_snap = LIFETIME.snapshot()
            lifetime_snap["fleet_ghz_now"] = round(fleet_ghz_now, 2) if fleet_ghz_devices else None
            lifetime_snap["fleet_ghz_devices"] = fleet_ghz_devices
            HISTORY.append({
                "t": round(now, 1),
                "gd": glpi_down,
                "gu": glpi_up,
                "gt": glpi_total,
                "nd": nuc_down_mbps,
                "nu": nuc_up_mbps,
                "cpu": cpu_by_name,
                "cpu_total": cpu_total_pct,
            })
            hist_list = list(HISTORY)
            peak_gd = round(max((h["gd"] for h in hist_list), default=0.0), 2)
            peak_gu = round(max((h["gu"] for h in hist_list), default=0.0), 2)
            peak_gt = round(max((h.get("gt", h["gd"] + h["gu"]) for h in hist_list),
                                default=0.0), 2)

            sunrise_ep, sunset_ep = sun_times_local()
            is_dark = auto_dark_now()

            STATE.update({
                "ui_version": ui_version_from_index(),
                "updated_at": int(now),
                "sunrise": _fmt_sun_time(sunrise_ep),
                "sunset": _fmt_sun_time(sunset_ep),
                "auto_dark": is_dark,
                "glpi_down_mbps": glpi_down,
                "glpi_up_mbps": glpi_up,
                "nuc_down_mbps": nuc_down_mbps,
                "nuc_up_mbps": nuc_up_mbps,
                "peak_glpi_down_mbps": peak_gd,
                "peak_glpi_up_mbps": peak_gu,
                "glpi_total_mbps": glpi_total,
                "peak_glpi_total_mbps": peak_gt,
                "cpu_total_pct": cpu_total_pct,
                "cpu_reporting_count": len(cpu_by_name),
                "reporting_count": 1 + len(combined_remote),
                "glpi_computers": GLPI_CACHE["computers"],
                "glpi_lan_live": GLPI_CACHE["glpi_lan_live"],
                "dns_queries_15m": ADGUARD_CACHE["queries_15m"],
                "dns_blocked_15m": ADGUARD_CACHE["blocked_15m"],
                "devices": device_rows,
                "history": hist_list,
                "version": app_version(),
                "lifetime": lifetime_snap,
            })
            LIFETIME.save()

        elapsed = time.time() - loop_start
        time.sleep(max(0.2, POLL_INTERVAL - elapsed))


class DashboardHandler(BaseHTTPRequestHandler):
    """Serve the dashboard HTML, JSON stats, reporter script, and receive device telemetry."""

    def log_message(self, fmt, *args):
        return

    def _send_bytes(self, status, content_type, data):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            with open(INDEX_PATH, "rb") as f:
                self._send_bytes(200, "text/html; charset=utf-8", f.read())
        elif path == "/reporter.py":
            with open(REPORTER_PATH, "rb") as f:
                self._send_bytes(200, "text/x-python; charset=utf-8", f.read())
        elif path == "/reporter.ps1":
            with open(PS1_REPORTER_PATH, "rb") as f:
                self._send_bytes(200, "text/plain; charset=utf-8", f.read())
        elif path == "/api/stats":
            with STATE_LOCK:
                payload = json.dumps(STATE).encode("utf-8")
            self._send_bytes(200, "application/json; charset=utf-8", payload)
        elif path == "/api/lifetime":
            with STATE_LOCK:
                payload = json.dumps(STATE.get("lifetime") or LIFETIME.snapshot()).encode("utf-8")
            self._send_bytes(200, "application/json; charset=utf-8", payload)
        elif path == "/health":
            self._send_bytes(200, "application/json; charset=utf-8", b'{"status":"ok","service":"home-net-clock"}')
        else:
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path != "/api/report":
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 8192:
                self._send_bytes(400, "application/json; charset=utf-8", b'{"ok":false}')
                return
            body = self.rfile.read(length)
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            self._send_bytes(400, "application/json; charset=utf-8", b'{"ok":false}')
            return

        ok = handle_remote_report(payload, self.client_address[0])
        if ok:
            self._send_bytes(200, "application/json; charset=utf-8", b'{"ok":true,"service":"home-net-clock"}')
        else:
            self._send_bytes(400, "application/json; charset=utf-8", b'{"ok":false}')


def main():
    threading.Thread(target=metadata_loop, daemon=True).start()
    threading.Thread(target=collector_loop, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), DashboardHandler)
    print(f"[*] Home Net Clock (GLPI-only) listening on http://{HOST}:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
