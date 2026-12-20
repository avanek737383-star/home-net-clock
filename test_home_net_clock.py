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
                   'Total Bandwidth','Total CPU (fleet avg)','DEVICE_COLORS',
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

if __name__=="__main__":
    test_cpu_stat_parse(); test_cpu_pct_delta(); test_layout_and_graphs(); test_reporters_send_cpu()
    print("4/4 tests pass")
