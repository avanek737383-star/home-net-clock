# Home Net Clock

iPad GLPI fleet display served persistently from the NUC (OpenRC
`home-net-clock`, port 8104): analog clock up top-left with the
color-coded device list below it, network graph upper-right (download,
upload, purple total bandwidth), CPU graph below it (thick total =
fleet average, thin lines per device, colors matching the device list).
Both graphs scroll as a whole — lines, grid, and time labels glide
together between 2-second polls. Physical devices only (VMs excluded),
sunrise/sunset auto-dark, connection-lost + Wi-Fi help overlays.

Reporters (`reporter.py` / `reporter.ps1`, v1.2.0) push rx/tx counters
and CPU % every 2s on the home LAN only; `reporter.py` self-updates
from the NUC every ~10 minutes. NUC CPU is read locally from
`/proc/stat`; node_exporter hosts are scraped for network + CPU.
