param(
    [Parameter(Mandatory = $true)]
    [string]$ConfigFile,
    [switch]$SkipWifi,
    [switch]$SkipVpn,
    [switch]$SkipCert,
    [switch]$NoLogin,
    [switch]$InstallTasks
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $ConfigFile)) {
    throw "Konfigurační soubor nebyl nalezen: $ConfigFile"
}

$RawJson = Get-Content -LiteralPath $ConfigFile -Raw -Encoding UTF8
$Cfg = $RawJson | ConvertFrom-Json

function Get-CurrentWifiSsid {
    try {
        $lines = & netsh wlan show interfaces 2>$null
        foreach ($line in $lines) {
            if ($line -match '^\s*SSID\s*:\s*(.+)$') {
                $val = $matches[1].Trim()
                if ($val -and $val -ne 'none') {
                    return $val
                }
            }
        }
    } catch {
        return ""
    }
    return ""
}

function Connect-WorkWifi {
    param(
        [string]$Ssid,
        [string]$Password
    )
    if ([string]::IsNullOrWhiteSpace($Ssid)) {
        return
    }
    $current = Get-CurrentWifiSsid
    if ($current -ieq $Ssid) {
        Write-Host "[Wi-Fi] Už jsi připojen k síti '$Ssid'."
        return
    }

    Write-Host "[Wi-Fi] Připojuji k síti '$Ssid'..."
    if (-not [string]::IsNullOrEmpty($Password)) {
        $escSsid = [System.Security.SecurityElement]::Escape($Ssid)
        $escPass = [System.Security.SecurityElement]::Escape($Password)
        $xml = @"
<?xml version="1.0"?>
<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">
  <name>$escSsid</name>
  <SSIDConfig>
    <SSID>
      <name>$escSsid</name>
    </SSID>
  </SSIDConfig>
  <connectionType>ESS</connectionType>
  <connectionMode>auto</connectionMode>
  <MSM>
    <security>
      <authEncryption>
        <authentication>WPA2PSK</authentication>
        <encryption>AES</encryption>
        <useOneX>false</useOneX>
      </authEncryption>
      <sharedKey>
        <keyType>passPhrase</keyType>
        <protected>false</protected>
        <keyMaterial>$escPass</keyMaterial>
      </sharedKey>
    </security>
  </MSM>
</WLANProfile>
"@
        $tmpXml = [IO.Path]::Combine([IO.Path]::GetTempPath(), "dochazka-wifi-" + [guid]::NewGuid().ToString("N") + ".xml")
        try {
            [IO.File]::WriteAllText($tmpXml, $xml, [Text.Encoding]::UTF8)
            & netsh wlan add profile "filename=$tmpXml" user=current | Out-Null
            if ($LASTEXITCODE -ne 0) {
                throw "Nepodařilo se uložit profil Wi-Fi '$Ssid'."
            }
        } finally {
            if ([IO.File]::Exists($tmpXml)) {
                [IO.File]::Delete($tmpXml)
            }
        }
    }

    & netsh wlan connect "name=$Ssid" "ssid=$Ssid" | Out-Null
    $connected = $false
    for ($i = 0; $i -lt 10; $i++) {
        Start-Sleep -Seconds 1
        if ((Get-CurrentWifiSsid) -ieq $Ssid) {
            $connected = $true
            break
        }
    }
    if ($connected) {
        Write-Host "[Wi-Fi] Připojeno k síti '$Ssid'."
    } else {
        Write-Warning "[Wi-Fi] Nepodařilo se automaticky ověřit připojení k '$Ssid' (síť nemusí být v dosahu)."
    }
}

# 1. Připojení k pracovní Wi-Fi (pokud ještě není připojená)
if (-not $SkipWifi -and $Cfg.local_wifi_name) {
    $wifiPass = if ($Cfg.local_wifi_password) { [string]$Cfg.local_wifi_password } else { "" }
    Connect-WorkWifi -Ssid ([string]$Cfg.local_wifi_name) -Password $wifiPass
}

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Sanitize-TunnelName {
    param([string]$Raw)
    $cleaned = ($Raw -replace '[^A-Za-z0-9_-]+', '-').Trim('-', '_')
    if (-not $cleaned) { return "work-vpn" }
    if ($cleaned.Length -gt 32) { return $cleaned.Substring(0, 32) }
    return $cleaned
}

# 1b. Nastavení osobního WireGuard VPN + automatické přepínání (VYP na pracovní Wi-Fi, ZAP mimo ni)
if (-not $SkipVpn -and $Cfg.vpn_client_conf) {
    $tunnelName = Sanitize-TunnelName -Raw ([string]($Cfg.vpn_tunnel_name))
    $appDataDir = Join-Path $env:LOCALAPPDATA "DochazkaSync"
    $vpnDir = Join-Path $appDataDir "vpn"
    New-Item -ItemType Directory -Path $vpnDir -Force | Out-Null
    $confPath = Join-Path $vpnDir "$tunnelName.conf"

    [IO.File]::WriteAllText($confPath, ([string]$Cfg.vpn_client_conf).Trim() + "`n", [Text.Encoding]::ASCII)
    try {
        $me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
        & icacls $confPath /inheritance:r /grant:r "${me}:(R,W)" "*S-1-5-18:(F)" "*S-1-5-32-544:(F)" | Out-Null
    } catch {
        # Best effort ACL hardening
    }
    Write-Host "[VPN] Osobní WireGuard profil uložen ($tunnelName.conf)."

    $toggleSrc = Join-Path $PSScriptRoot "windows\vpn-auto-toggle.ps1"
    $toggleDst = Join-Path $appDataDir "vpn-auto-toggle.ps1"
    if (Test-Path -LiteralPath $toggleSrc) {
        Copy-Item -LiteralPath $toggleSrc -Destination $toggleDst -Force
    }

    $wgExe = Join-Path $env:ProgramFiles "WireGuard\wireguard.exe"
    if (-not (Test-Path -LiteralPath $wgExe) -and (Get-Command winget -ErrorAction SilentlyContinue)) {
        Write-Host "[VPN] WireGuard nenalezen, instaluji přes winget..."
        & winget install --id WireGuard.WireGuard -e --silent --accept-package-agreements --accept-source-agreements | Out-Null
    }

    if ((Test-IsAdministrator) -and (Test-Path -LiteralPath $wgExe)) {
        $svcName = "WireGuardTunnel`$$tunnelName"
        if ($null -eq (Get-Service -Name $svcName -ErrorAction SilentlyContinue)) {
            Write-Host "[VPN] Instaluji Windows službu '$svcName'..."
            & $wgExe /installtunnelservice $confPath | Out-Null
            Start-Sleep -Seconds 2
        }

        if ($Cfg.vpn_auto_switch -and $Cfg.local_wifi_name -and (Test-Path -LiteralPath $toggleDst)) {
            $workSsidEsc = [System.Security.SecurityElement]::Escape([string]$Cfg.local_wifi_name)
            $tunnelEsc = [System.Security.SecurityElement]::Escape($tunnelName)
            $scriptEsc = [System.Security.SecurityElement]::Escape($toggleDst)
            $taskXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Automaticky vypina WireGuard VPN na pracovni Wi-Fi a zapina mimo ni.</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled></LogonTrigger>
    <EventTrigger>
      <Enabled>true</Enabled>
      <Subscription>&lt;QueryList&gt;&lt;Query Id="0" Path="Microsoft-Windows-WLAN-AutoConfig/Operational"&gt;&lt;Select Path="Microsoft-Windows-WLAN-AutoConfig/Operational"&gt;*[System[(EventID=8001 or EventID=8003)]]&lt;/Select&gt;&lt;/Query&gt;&lt;/QueryList&gt;</Subscription>
    </EventTrigger>
    <EventTrigger>
      <Enabled>true</Enabled>
      <Subscription>&lt;QueryList&gt;&lt;Query Id="0" Path="Microsoft-Windows-NetworkProfile/Operational"&gt;&lt;Select Path="Microsoft-Windows-NetworkProfile/Operational"&gt;*[System[(EventID=10000 or EventID=10001)]]&lt;/Select&gt;&lt;/Query&gt;&lt;/QueryList&gt;</Subscription>
    </EventTrigger>
    <TimeTrigger>
      <Repetition><Interval>PT5M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
      <StartBoundary>2026-01-01T00:00:00</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>S-1-5-18</UserId>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <Enabled>true</Enabled>
    <Hidden>true</Hidden>
    <ExecutionTimeLimit>PT1M</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>powershell.exe</Command>
      <Arguments>-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "$scriptEsc" -WorkWifiSsid "$workSsidEsc" -TunnelName "$tunnelEsc"</Arguments>
    </Exec>
  </Actions>
</Task>
"@
            Register-ScheduledTask -TaskName "DochazkaSync-VpnAutoToggle" -Xml $taskXml -Force | Out-Null
            Write-Host "[VPN] Automatické přepínání VPN aktivováno (VYP na '$($Cfg.local_wifi_name)', ZAP mimo ni)."
            & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $toggleDst -WorkWifiSsid ([string]$Cfg.local_wifi_name) -TunnelName $tunnelName
        }
    } elseif (-not (Test-IsAdministrator)) {
        Write-Warning "[VPN] Pro instalaci WireGuard služby a automatického přepínání spusť PowerShell jako Správce:"
        Write-Host "      powershell -ExecutionPolicy Bypass -File `"$PSCommandPath`" -ConfigFile `"$ConfigFile`" -SkipWifi -SkipCert -NoLogin"
    } elseif (-not (Test-Path -LiteralPath $wgExe)) {
        Write-Warning "[VPN] Nainstaluj WireGuard z https://www.wireguard.com/install/ a poté spusť skript znovu jako Správce."
    }
}

# 2. Volitelná instalace lokálního HTTPS CA certifikátu
if (-not $SkipCert -and $Cfg.cert_crt_url) {
    $tmpCrt = [IO.Path]::Combine([IO.Path]::GetTempPath(), "dochazka-ca-" + [guid]::NewGuid().ToString("N") + ".crt")
    try {
        Write-Host "[Cert] Stahuji a instaluji lokální CA certifikát..."
        & curl.exe -fsSL ([string]$Cfg.cert_crt_url) -o $tmpCrt
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "[Cert] Stažení certifikátu selhalo (pokračuji dál)."
        } else {
            Import-Certificate -FilePath $tmpCrt -CertStoreLocation Cert:\CurrentUser\Root | Out-Null
            Write-Host "[Cert] Certifikát nainstalován (restartuj prohlížeč, pokud byl otevřený)."
        }
    } catch {
        Write-Warning "[Cert] Instalace certifikátu selhala: $($_.Exception.Message)"
    } finally {
        if ([IO.File]::Exists($tmpCrt)) {
            [IO.File]::Delete($tmpCrt)
        }
    }
}

# 3. Registrace na serveru a volitelné spuštění přihlášení k Microsoft 365
if ($Cfg.portal_url) {
    $portalUrl = ([string]$Cfg.portal_url).TrimEnd("/")
    $payloadObj = $RawJson | ConvertFrom-Json
    $payloadObj | Add-Member -NotePropertyName "start_login" -NotePropertyValue (-not $NoLogin) -Force
    $payloadJson = $payloadObj | ConvertTo-Json -Depth 16 -Compress

    Write-Host "[Enroll] Registruji uživatele na $portalUrl/api/enroll/import..."
    $resp = $null
    try {
        $resp = Invoke-RestMethod `
            -Uri "$portalUrl/api/enroll/import" `
            -Method Post `
            -ContentType "application/json; charset=utf-8" `
            -Body ([Text.Encoding]::UTF8.GetBytes($payloadJson))
    } catch {
        $tmpBody = [IO.Path]::Combine([IO.Path]::GetTempPath(), "dochazka-enroll-" + [guid]::NewGuid().ToString("N") + ".json")
        try {
            [IO.File]::WriteAllText($tmpBody, $payloadJson, [Text.Encoding]::UTF8)
            $curlOut = & curl.exe -fsS -X POST -H "Content-Type: application/json" --data-binary "@$tmpBody" "$portalUrl/api/enroll/import"
            if ($LASTEXITCODE -eq 0 -and $curlOut) {
                $resp = $curlOut | ConvertFrom-Json
            } else {
                throw
            }
        } finally {
            if ([IO.File]::Exists($tmpBody)) {
                [IO.File]::Delete($tmpBody)
            }
        }
    }

    Write-Host "[Enroll] Hotovo: $(($resp.enrolled) -join ', ')"
    if ($resp.device_flow -and $resp.device_flow.status -eq "pending") {
        Write-Host ""
        Write-Host "=== Připojení Microsoft 365 (Outlook kalendář + Excel) ==="
        Write-Host "1. Otevři: $($resp.device_flow.verification_uri)"
        Write-Host "2. Zadej kód: $($resp.device_flow.user_code)"
        Write-Host "Čekám na dokončení přihlášení..."

        $uid = [string]($resp.enrolled[0])
        $headers = @{}
        if ($Cfg.enroll_code) {
            $headers["Authorization"] = "Bearer $($Cfg.enroll_code)"
        }
        $deadline = (Get-Date).AddMinutes(10)
        while ((Get-Date) -lt $deadline) {
            Start-Sleep -Seconds 3
            try {
                $st = Invoke-RestMethod -Uri "$portalUrl/api/enroll/$uid/status" -Headers $headers -Method Get
                if ($st.ms_connected -or $st.flow_status -eq "completed") {
                    Write-Host "[M365] Úspěšně připojeno!"
                    break
                }
                if ($st.flow_status -eq "error") {
                    Write-Warning "[M365] Chyba přihlášení: $($st.error)"
                    break
                }
            } catch {
                # Keep polling until deadline
            }
        }
    } elseif ($resp.device_flow -and $resp.device_flow.status -eq "error") {
        Write-Warning "[M365] Chyba spuštění přihlášení: $($resp.device_flow.error)"
    }
}

# 4. Volitelná instalace plánovaných úloh pro Windows Wi-Fi klienta
if ($InstallTasks) {
    $tasksScript = Join-Path $PSScriptRoot "windows\install-tasks.ps1"
    if (Test-Path -LiteralPath $tasksScript) {
        & $tasksScript
    }
}
