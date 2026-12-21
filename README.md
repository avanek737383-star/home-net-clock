# Home Net Clock

iPad GLPI fleet display served persistently from the NUC (OpenRC
`home-net-clock`, port 8104): analog clock filling its whole box (Roman numerals at every hour,
tilted radially like a real clock face, smooth sweeping second hand,
no label/digital time/date) in the top half
of the left column with the color-coded device list (taller pills,
names wrapping onto multiple lines instead of ellipsizing) filling the
bottom half; network graph (download, upload, purple total
bandwidth) and CPU graph (per-device lines, colors matching the
device list) split the right column half and half.
Both graphs scroll as a whole — lines, grid, and time labels glide
together between 2-second polls. Physical devices only (VMs excluded),
sunrise/sunset auto-dark, connection-lost + Wi-Fi help overlays.

Reporters (`reporter.py` / `reporter.ps1`, v1.2.0) push rx/tx counters
and CPU % every 2s on the home LAN only; `reporter.py` self-updates
from the NUC every ~10 minutes. The PXE Inspiron 3668 runs it too
(v1.3.5): python3 + reporter are baked into its NUC apkovl overlay so
they self-start every PXE boot, and the server aliases its
`inspiron-3668` hostname to its own pill (GLPI calls both Slax boxes
"slax", so IP mapping alone would light up the OptiPlex as well). NUC CPU is read locally from
`/proc/stat`; node_exporter hosts are scraped for network + CPU.

Lifetime totals (v1.3.0): the NUC accumulates observed network bytes
(download/upload/combined), wall-clock monitored time, per-device CPU
time, estimated CPU cycles (busy fraction x cores x GHz, integrated
every 2s, only where cores+GHz are reported), and GHz-seconds of
capacity monitored (with average GHz/core) in `lifetime.json`
(atomic writes, gitignored, survives restarts; started from zero
Dec 20, 2026 -- no earlier history existed to seed). The iPad shows a
live totals strip; `/api/lifetime` serves the same snapshot.
`publish_totals.py` publishes `data/home-net-clock-totals.json` to the
portfolio site nightly at 3:00 AM America/Detroit (NUC crontab),
committing only when totals changed.
