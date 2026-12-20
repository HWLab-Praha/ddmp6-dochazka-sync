param(
    [Parameter(Mandatory = $true)]
    [string]$WorkWifiSsid,
    [Parameter(Mandatory = $true)]
    [string]$TunnelName
)

$ErrorActionPreference = "SilentlyContinue"

function Get-CurrentWifiSsid {
    $lines = & netsh wlan show interfaces 2>$null
    foreach ($line in $lines) {
        if ($line -match '^\s*SSID\s*:\s*(.+)$') {
            $val = $matches[1].Trim()
            if ($val -and $val -ne 'none') {
                return $val
            }
        }
    }
    return ""
}

function Test-HasUplinkAdapter {
    try {
        $adapters = Get-NetAdapter -Physical -ErrorAction Stop | Where-Object {
            $_.Status -eq "Up" -and
            $_.InterfaceDescription -notmatch "WireGuard|Loopback|Virtual|Hyper-V|TAP|TUN"
        }
        return ($null -ne $adapters -and @($adapters).Count -gt 0)
    } catch {
        return $true
    }
}

$svcName = "WireGuardTunnel`$$TunnelName"
$svc = Get-Service -Name $svcName -ErrorAction SilentlyContinue
if ($null -eq $svc) {
    exit 0
}

$currentSsid = Get-CurrentWifiSsid
if ($currentSsid -and ($currentSsid -ieq $WorkWifiSsid)) {
    # Na pracovní Wi-Fi -> VPN vypnout
    if ($svc.Status -eq "Running") {
        Stop-Service -Name $svcName -Force -ErrorAction SilentlyContinue
    }
} else {
    # Mimo pracovní Wi-Fi -> pokud je aktivní připojení k síti, VPN zapnout
    if ((Test-HasUplinkAdapter) -and ($svc.Status -eq "Stopped")) {
        Start-Service -Name $svcName -ErrorAction SilentlyContinue
    }
}
