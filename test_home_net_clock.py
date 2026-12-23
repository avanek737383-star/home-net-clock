import importlib.util, os
BASE=os.path.dirname(os.path.abspath(__file__))
spec=importlib.util.spec_from_file_location("hnc_server", os.path.join(BASE,"server.py"))
srv=importlib.util.module_from_spec(spec); spec.loader.exec_module(srv)
html=open(os.path.join(BASE,"index.html"),encoding="utf-8").read()
rep=open(os.path.join(BASE,"reporter.py"),encoding="utf-8").read()
ps1=open(os.path.join(BASE,"reporter.ps1"),encoding="utf-8").read()

def test_cpu_stat_parse():
    assert srv.parse_cpu_stat_line("cpu  100 0 100 800 0 0 0 0 0 0")==(1000,800)
    assert srv.parse_cpu_stat_line("cpu0 1 2 3") is None

def test_cpu_pct_delta():
    assert srv.cpu_pct_from_deltas(1000,800,2000,1300)==50.0
    assert srv.cpu_pct_from_deltas(None,0,2000,1300) is None
    assert srv.clean_cpu_pct(150)==100.0
    assert srv.clean_cpu_pct("x") is None
    assert srv.clean_cpu_pct(float("nan")) is None

def test_layout_and_graphs():
    for needle in ('id="traffic-chart"','id="cpu-chart"','id="glpi-total"',
                   'Total Bandwidth','DEVICE_COLORS',
                   'color = CPU line','left-col','right-col','cpu-pane'):
        assert needle in html, needle
    # purple total line + whole-graph scrolling on absolute 15s boundaries
    assert '#c084fc' in html and '#9333ea' in html
    assert 'Math.ceil((nowSec - WINDOW_SEC) / 15) * 15' in html
    assert 'requestAnimationFrame(animateCharts)' in html
    # 2-second polling, not 5
    assert 'setInterval(pollStats, 2000)' in html
    assert 'setInterval(pollStats, 5000)' not in html

def test_reporters_send_cpu():
    assert '"cpu_pct": cpu_pct' in rep
    assert 'cpu_pct = $cpuPct' in ps1
    assert srv.POLL_INTERVAL==2.0


# --- v1.3.0 lifetime totals ---
import json as _json, tempfile as _tempfile
_lspec=importlib.util.spec_from_file_location("hnc_lifetime", os.path.join(BASE,"lifetime.py"))
lt=importlib.util.module_from_spec(_lspec); _lspec.loader.exec_module(lt)
_pspec=importlib.util.spec_from_file_location("hnc_publish", os.path.join(BASE,"publish_totals.py"))
pub=importlib.util.module_from_spec(_pspec); _pspec.loader.exec_module(pub)

def test_counter_delta_rules():
    assert lt.counter_delta(None,100,2.0) is None          # first sighting = baseline
    assert lt.counter_delta(100,300,2.0)==200
    assert lt.counter_delta(100,300,60.0) is None          # long gap: unobserved
    assert lt.counter_delta(100,50,2.0) is None            # reset/reboot
    assert lt.counter_delta(2**32-100,50,2.0)==150         # 32-bit wrap
    assert lt.counter_delta(0,10**12,2.0) is None          # implausible jump

def test_lifetime_accumulation_and_persistence():
    with _tempfile.TemporaryDirectory() as d:
        path=os.path.join(d,"lifetime.json")
        t=lt.LifetimeTotals(path, now=1000000)
        t.note_monitored(2.0); t.note_monitored(999.0)     # tick credit capped
        assert t.snapshot()["monitored_seconds"]==12.0
        t.note_network("host-a","Device A",1000,500,3000,1500,2.0,now=1000002)
        t.note_network("host-a","Device A",3000,1500,10,10,2.0,now=1000004)  # reset
        # 50% busy, 4 cores, 2.4 GHz, 2s -> 0.5*4*2.4e9*2 cycles
        t.note_cpu("host-a","Device A",50.0,4,2.4,"test",2.0,now=1000004)
        # No GHz reported: CPU time counts, cycles do not (never invented)
        t.note_cpu("host-b","Device B",25.0,8,None,None,2.0,now=1000004)
        snap=t.snapshot()
        assert snap["fleet"]["download_bytes"]==2000 and snap["fleet"]["upload_bytes"]==1000
        assert snap["fleet"]["combined_bytes"]==3000
        assert abs(snap["fleet"]["estimated_cycles"]-9.6e9)<1
        assert abs(snap["fleet"]["ghz_seconds_capacity"]-19.2)<1e-9
        assert snap["fleet"]["avg_ghz_per_core"]==2.4
        assert snap["fleet"]["devices_with_cycles"]==1
        assert snap["fleet"]["devices_with_cpu_time"]==2
        assert snap["fleet"]["counter_resets"]==1
        assert "host-a" not in _json.dumps(snap)           # internal names never publish
        assert t.save(force=True)
        t2=lt.LifetimeTotals(path)                          # survives restart
        assert t2.snapshot()["fleet"]["combined_bytes"]==3000
        assert t2.snapshot()["started_at"]==1000000

def test_publish_canonical_idempotent():
    a={"published_at":"x","monitored_seconds":3661,"fleet":{"download_bytes":5}}
    b={"published_at":"y","monitored_seconds":3699,"fleet":{"download_bytes":5}}
    c={"published_at":"y","monitored_seconds":3699,"fleet":{"download_bytes":6}}
    assert pub.canonical(a)==pub.canonical(b)              # timestamp/minute jitter = no commit
    assert pub.canonical(a)!=pub.canonical(c)

def test_totals_strip_and_reporter_fields():
    html2=open(os.path.join(BASE,"index.html"),encoding="utf-8").read()
    rep2=open(os.path.join(BASE,"reporter.py"),encoding="utf-8").read()
    ps12=open(os.path.join(BASE,"reporter.ps1"),encoding="utf-8").read()
    assert 'id="lifetime-strip"' in html2 and 'renderLifetime' in html2
    assert '"cpu_cores": cpu_info[0]' in rep2 and 'read_cpu_info' in rep2
    assert 'cpu_cores = $cpuCores' in ps12 and 'MaxClockSpeed' in ps12
    assert open(os.path.join(BASE,"VERSION"),encoding="utf-8").read().strip()=="1.3.11"

def test_v131_display_fixes():
    html = open(os.path.join(BASE, "index.html"), encoding="utf-8").read()
    assert "WI-FI HELP" not in html
    assert "cpu-total" not in html and "h.cpu_total" not in html
    assert 'content="black-translucent"' in html  # status bar always dark
    assert "calc(50% - 4px)" in html  # two-column device names
    assert "Andrew[\\u2019']s" in html  # strip possessive in display
    assert "#ff3b30" in html and "#0a84ff" in html  # distinct palette

def test_v132_half_split_roman_clock():
    html = open(os.path.join(BASE, "index.html"), encoding="utf-8").read()
    assert "digital-date" not in html  # clock box is just the clock, no date
    assert '"XII", "I", "II", "III", "IIII", "V"' in html  # roman at every hour
    assert '"VI", "VII", "VIII", "IX", "X", "XI"' in html
    assert html.count("flex: 1 1 0") >= 4  # clock/devices + network/CPU halves
    assert 'var UI_VERSION = "18"' in html

def test_v133_full_box_radial_clock():
    html = open(os.path.join(BASE, "index.html"), encoding="utf-8").read()
    assert "Local Time" not in html and "digital-time" not in html
    assert "clock-footer" not in html  # no label/footer: dial fills the box
    assert "max-width: none" in html and "max-height: none" in html
    # numerals tilted radially by hour angle, like an actual clock
    assert '"rotate(" + (h * 30)' in html

def test_v134_smooth_second_multiline_pills():
    html = open(os.path.join(BASE, "index.html"), encoding="utf-8").read()
    assert "getMilliseconds() / 1000" in html  # fractional secs = smooth sweep
    assert "setInterval(updateClock, 1000)" not in html  # no 1s tick
    assert "min-height: 52px" in html  # taller device pills
    assert "align-content: stretch" in html  # pill rows fill the half
    # pill names wrap instead of ellipsizing
    name_block = html.split(".pill-name {",1)[1].split("}",1)[0]
    assert "white-space: normal" in name_block
    assert "text-overflow" not in name_block

def test_v135_inspiron_reporter_alias():
    # PXE Inspiron reports as inspiron-3668; GLPI calls both Slax boxes
    # "slax", so the alias must win over the IP map or the OptiPlex pill
    # would show the Inspiron's CPU too.
    assert srv.REPORTER_ALIASES["inspiron-3668"]=="Andrew\u2019s Dell Inspiron 3668"
    assert srv.friendly_name("inspiron-3668","")=="Andrew\u2019s Dell Inspiron 3668"
    assert srv.friendly_name("Andrew\u2019s Dell Inspiron 3668","")=="Andrew\u2019s Dell Inspiron 3668"
    src=open(os.path.join(BASE,"server.py"),encoding="utf-8").read()
    assert "REPORTER_ALIASES.get(raw_host)" in src
    assert "friendly_name(name, model) in combined_remote" in src

def test_v136_dan_pc_reporter_alias():
    assert srv.REPORTER_ALIASES["dan-pc-optiplex-9020"]=="Andrew\u2019s Dell OptiPlex 9020"
    assert srv.friendly_name("dan-pc-optiplex-9020","")=="Andrew\u2019s Dell OptiPlex 9020"

def test_v137_fedora_glpi_name_maps_to_optiplex_pill():
    # Dec 20 2026 GLPI agent inventory renamed Dan PC slax -> fedora in
    # GLPI (#15, same serial/UUID). The GLPI pill must stay the Dell
    # OptiPlex name the reporter alias targets, or a duplicate pill with
    # no CPU appears beside the reporting one.
    assert srv.friendly_name("fedora","OptiPlex 9020")=="Andrew’s Dell OptiPlex 9020"
    assert srv.friendly_name("slax","OptiPlex 9020")=="Andrew’s Dell OptiPlex 9020"





def test_v138_bigger_garamond_numerals():
    html = open(os.path.join(BASE, "index.html"), encoding="utf-8").read()
    # old-style serif stack, Garamond first (Andrew, Dec 20)
    assert "Garamond" in html and "Baskerville" in html and "serif" in html
    dial = html.split(".dial-num {",1)[1].split("}",1)[0]
    assert "font-family:" in dial and "Garamond" in dial
    # numerals a little bigger: 24 / 21 / 19 by length, was 18 / 15
    assert '"19"' in html and '"21"' in html and '"24"' in html
    assert '? "15" : "18"' not in html


def test_v139_smooth_strip_chart_scrolling():
    # Dec 22 2026: Andrew's iPad video showed the graphs "waving" as
    # they redrew. Root causes pinned here so they cannot regress:
    # (1) newest point inserted inset from the right edge with a flat
    # hold, (2) y-axis eased per animation frame toward a per-poll
    # jumping target, (3) grid step flipping at ladder thresholds,
    # (4) time labels counting up as their gridline scrolled.
    html = open(os.path.join(BASE, "index.html"), encoding="utf-8").read()
    assert 'var UI_VERSION = "18"' in html
    # lagged chart clock: right edge anchored at the previous sample,
    # newest segment interpolated in at the corner
    assert "anchorDisplaySec = prev.t" in html
    assert "edgeV = prevV + (nextV - prevV) * frac" in html
    assert "advanceChartClock" in html and "noteNewData(data)" in html
    # never invent data past the newest sample
    assert "displayNowSec = latestSampleSec" in html
    assert "netScale = netTarget" in html  # no clipped-flat startup
    # axis: targets set per poll only, eased by elapsed time w/ deadband
    assert "function smoothScale(current, target, dtSec)" in html
    assert "Math.exp(-dtSec / tau)" in html
    assert "* 0.35;" not in html.split("function smoothScale")[1].split("}")[0]
    draw = html.split("function drawCharts()")[1].split("function reloadOnce")[0]
    assert "smoothScale(" not in draw  # no per-frame axis easing
    assert "netTarget" not in draw and "cpuTargetScale" not in draw
    # grid step hysteresis + fixed time labels
    assert "g.gridStep" in html and "maxVal / step < 3" in html
    assert "for (var ago = 75; ago >= 0; ago -= 15)" in html
    # iOS 12 Safari: no optional chaining / arrow functions / let / const
    assert "?." not in html and "=>" not in html
    assert "\n  let " not in html and "\n  const " not in html
    # connection auto-recovery unchanged: overlay after 3 fails, reload
    # on the first success after a loss
    assert "failStreak >= 3" in html
    assert "window.location.reload(true)" in html


if __name__=="__main__":
    test_cpu_stat_parse(); test_cpu_pct_delta(); test_layout_and_graphs(); test_reporters_send_cpu()
    test_counter_delta_rules(); test_lifetime_accumulation_and_persistence()
    test_publish_canonical_idempotent(); test_totals_strip_and_reporter_fields(); test_v131_display_fixes(); test_v132_half_split_roman_clock(); test_v133_full_box_radial_clock(); test_v134_smooth_second_multiline_pills(); test_v135_inspiron_reporter_alias(); test_v136_dan_pc_reporter_alias(); test_v137_fedora_glpi_name_maps_to_optiplex_pill(); test_v138_bigger_garamond_numerals(); test_v139_smooth_strip_chart_scrolling()
    print("17/17 tests pass")

def test_v1310_black_status_bar_both_themes():
    html = open(os.path.join(BASE, "index.html"), encoding="utf-8").read()
    assert 'content="black-translucent"' in html
    assert '<meta name="theme-color" content="#000000">' in html
    assert "viewport-fit=cover" in html
    assert "body.theme-light::before" in html and "body.theme-dark::before" in html
    assert "background:#000000 !important" in html
    assert "html { background:#000000; }" in html

def test_v1311_slim_status_bar():
    html = open(os.path.join(BASE, "index.html"), encoding="utf-8").read()
    assert "height:20px;" in html and "height:30px" not in html
