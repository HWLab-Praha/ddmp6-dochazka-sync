param(
    [Parameter(Mandatory = $true)]
    [string]$ConfigFile,
    [switch]$SkipWifi,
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
