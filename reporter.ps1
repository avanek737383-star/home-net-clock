$hostName = if ($env:COMPUTERNAME) { $env:COMPUTERNAME } else { [System.Net.Dns]::GetHostName() }
$cpuCores = $null; $cpuGhz = $null; $cpuInfoTick = -100; $loopTick = 0

while ($true) {
  try {
    $nic = [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() | Where-Object {
      $_.OperationalStatus -eq 'Up' -and ($_.GetIPProperties().GatewayAddresses.Address.IPAddressToString -contains '192.168.0.1')
    } | Select-Object -First 1

    if ($nic) {
      $st = $nic.GetIPStatistics()
      $cpuPct = $null
      try {
        $cpuPct = [math]::Round((Get-Counter '\Processor(_Total)\% Processor Time' -ErrorAction Stop).CounterSamples[0].CookedValue, 1)
        if ($cpuPct -gt 100) { $cpuPct = 100 }
        if ($cpuPct -lt 0) { $cpuPct = 0 }
      } catch {}
      $loopTick++
      if (($loopTick - $cpuInfoTick) -ge 30) {
        # Refresh cores/GHz ~every 60s; CIM is too heavy for every 2s report.
        try {
          $procs = @(Get-CimInstance Win32_Processor -ErrorAction Stop)
          $cpuCores = ($procs | Measure-Object -Property NumberOfLogicalProcessors -Sum).Sum
          $mhz = ($procs | Measure-Object -Property MaxClockSpeed -Average).Average
          if ($mhz) { $cpuGhz = [math]::Round($mhz / 1000, 3) }
          $cpuInfoTick = $loopTick
        } catch {}
      }
      $body = @{
        host = $hostName
        iface = $nic.Name
        rx_bytes = [int64]$st.BytesReceived
        tx_bytes = [int64]$st.BytesSent
        cpu_pct = $cpuPct
        cpu_cores = $cpuCores
        cpu_ghz = $cpuGhz
        cpu_ghz_source = 'Win32_Processor MaxClockSpeed (nominal)'
        reporter_version = '1.3.0'
      } | ConvertTo-Json -Compress
      $res = Invoke-RestMethod -Uri 'http://192.168.0.202:8104/api/report' -Method Post -ContentType 'application/json' -Body $body -TimeoutSec 1
      if ($res.service -eq 'home-net-clock') {
        Start-Sleep -Seconds 2
        continue
      }
    }
  } catch {}
  Start-Sleep -Seconds 10
}
