#!/usr/bin/env python3
"""Publish Home Net Clock lifetime totals to the portfolio website.

Run nightly at 03:00 America/Detroit from the NUC crontab (the NUC's
localtime is US/Michigan), and manually any time for a fresh snapshot:

    python3 publish_totals.py [--dry-run]

What it does:
- Reads lifetime.json (written atomically by server.py) through
  lifetime.LifetimeTotals.snapshot(), which strips internal hostnames --
  the published JSON carries friendly device names and totals only,
  never IPs or MACs.
- Adds the live fleet GHz / reporting counts from /api/stats when the
  service answers; if it does not, publishes the stored totals and says
  live data was unavailable instead of inventing it.
- Writes data/home-net-clock-totals.json in a dedicated portfolio
  worktree (/home/avanek/portfolio-sync-netclock, never /tmp, never the
  dirty main tree), reset to origin/master each run.
- Commits + pushes HEAD:master only when the totals actually changed
  (published_at alone never triggers a commit), retrying once after a
  fetch/reset if a telemetry commit raced the push.
- Prints one line per outcome so the cron log shows success/failure.
"""

import json
import os
import subprocess
import sys
import time
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
from lifetime import LifetimeTotals  # noqa: E402

LIFETIME_PATH = os.environ.get(
    "HOME_NET_CLOCK_LIFETIME", os.path.join(BASE_DIR, "lifetime.json"))
PORTFOLIO_REPO = os.environ.get(
    "PORTFOLIO_REPO", "/home/avanek/agy-work/portfolio")
WORKTREE = os.environ.get(
    "HOME_NET_CLOCK_WT", "/home/avanek/portfolio-sync-netclock")
STATS_URL = os.environ.get(
    "HOME_NET_CLOCK_STATS", "http://127.0.0.1:8104/api/stats")
DATA_REL = "data/home-net-clock-totals.json"


def build_snapshot():
    if not os.path.exists(LIFETIME_PATH):
        raise SystemExit(
            "publish_totals: %s does not exist yet -- is home-net-clock "
            "running v1.3.0+? Nothing published." % LIFETIME_PATH)
    totals = LifetimeTotals(LIFETIME_PATH)
    snap = totals.snapshot()
    try:
        with open(os.path.join(BASE_DIR, "VERSION"), encoding="utf-8") as f:
            snap["version"] = f.read().strip()
    except Exception:
        snap["version"] = None
    snap["published_at"] = time.strftime(
        "%Y-%m-%dT%H:%M:%S%z", time.localtime())
    snap["published_by"] = "NUC nightly 3 AM publish (publish_totals.py)"
    snap["live"] = None
    try:
        with urllib.request.urlopen(STATS_URL, timeout=3.0) as resp:
            stats = json.loads(resp.read().decode("utf-8"))
        lifetime_live = stats.get("lifetime") or {}
        snap["live"] = {
            "fleet_ghz_now": lifetime_live.get("fleet_ghz_now"),
            "cpu_reporting_count": stats.get("cpu_reporting_count"),
            "reporting_count": stats.get("reporting_count"),
            "glpi_computers": stats.get("glpi_computers"),
        }
    except Exception as exc:
        snap["live_error"] = "live /api/stats unavailable: %s" % exc
    return snap


def canonical(snap):
    """Snapshot minus volatile fields, for the changed-or-not decision."""
    clone = dict(snap)
    for key in ("published_at", "live", "live_error", "last_saved_at"):
        clone.pop(key, None)
    # Monitored time grows every tick; round to whole minutes so a manual
    # rerun a few seconds later is a no-op, while the nightly run (a day
    # of growth) always counts as changed.
    clone["monitored_seconds"] = int(clone.get("monitored_seconds", 0) // 60 * 60)
    return json.dumps(clone, sort_keys=True)


def run(cmd, cwd=None):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def publish(snap, dry_run=False):
    fleet = snap["fleet"]
    summary = (
        "download %.3f GB, upload %.3f GB, monitored %.2f h, "
        "est. %.3e cycles, %.1f GHz-s capacity" % (
            fleet["download_bytes"] / 1e9, fleet["upload_bytes"] / 1e9,
            snap["monitored_seconds"] / 3600.0, fleet["estimated_cycles"],
            fleet["ghz_seconds_capacity"]))
    if dry_run:
        print("[publish-totals] dry run: %s" % summary)
        print(json.dumps(snap, indent=1, sort_keys=True))
        return 0

    # Dedicated worktree, self-healing like refresh-public-data.sh.
    res = run(["git", "-C", PORTFOLIO_REPO, "fetch", "--quiet", "origin", "master"])
    if res.returncode != 0:
        print("[publish-totals] FAILED fetch: %s" % res.stderr.strip(), file=sys.stderr)
        return 1
    if not os.path.exists(os.path.join(WORKTREE, ".git")):
        res = run(["git", "-C", PORTFOLIO_REPO, "worktree", "add", "--detach",
                   WORKTREE, "origin/master"])
        if res.returncode != 0:
            print("[publish-totals] FAILED worktree add: %s" % res.stderr.strip(),
                  file=sys.stderr)
            return 1
    lock = os.path.join(WORKTREE, ".publish-totals.lock")
    try:
        os.mkdir(lock)
    except FileExistsError:
        print("[publish-totals] another publish is running; skipping")
        return 0
    try:
        for attempt in (1, 2):
            run(["git", "-C", WORKTREE, "fetch", "--quiet", "origin", "master"])
            res = run(["git", "-C", WORKTREE, "reset", "--hard", "--quiet",
                       "origin/master"])
            if res.returncode != 0:
                print("[publish-totals] FAILED reset: %s" % res.stderr.strip(),
                      file=sys.stderr)
                return 1
            target = os.path.join(WORKTREE, DATA_REL)
            old = None
            if os.path.exists(target):
                try:
                    with open(target, encoding="utf-8") as f:
                        old = json.load(f)
                except Exception:
                    old = None
            if old is not None and canonical(old) == canonical(snap):
                print("[publish-totals] totals unchanged; nothing to publish (%s)"
                      % summary)
                return 0
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as f:
                json.dump(snap, f, indent=1, sort_keys=True)
                f.write("\n")
            run(["git", "-C", WORKTREE, "add", DATA_REL])
            msg = ("Update live Home Net Clock lifetime totals: "
                   "%.3f GB down / %.3f GB up, %.1f h monitored, "
                   "est. %.3e CPU cycles" % (
                       fleet["download_bytes"] / 1e9,
                       fleet["upload_bytes"] / 1e9,
                       snap["monitored_seconds"] / 3600.0,
                       fleet["estimated_cycles"]))
            res = run(["git", "-C", WORKTREE, "commit", "--quiet", "-m", msg])
            if res.returncode != 0:
                print("[publish-totals] FAILED commit: %s" % res.stderr.strip(),
                      file=sys.stderr)
                return 1
            res = run(["git", "-C", WORKTREE, "push", "--quiet",
                       "origin", "HEAD:master"])
            if res.returncode == 0:
                head = run(["git", "-C", WORKTREE, "rev-parse", "--short", "HEAD"])
                print("[publish-totals] published %s (%s)"
                      % (head.stdout.strip(), summary))
                return 0
            print("[publish-totals] push attempt %d failed (telemetry race?): %s"
                  % (attempt, res.stderr.strip()), file=sys.stderr)
        print("[publish-totals] FAILED push after retry", file=sys.stderr)
        return 1
    finally:
        try:
            os.rmdir(lock)
        except Exception:
            pass


def main():
    dry_run = "--dry-run" in sys.argv[1:]
    return publish(build_snapshot(), dry_run=dry_run)


if __name__ == "__main__":
    sys.exit(main())
