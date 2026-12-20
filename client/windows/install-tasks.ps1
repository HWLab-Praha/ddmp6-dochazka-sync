param(
    [string]$SyncTime = "22:00"
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$EntryScript = Join-Path $ProjectRoot "server\dochazka.py"
$VenvPythonW = Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe"
$VenvPython  = Join-Path $ProjectRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $EntryScript)) {
    throw "Nenalezen skript: $EntryScript"
}
if (-not (Test-Path $VenvPython)) {
    throw "Nenalezeno virtuální prostředí: $VenvPython. Nejprve vytvořte .venv a nainstalujte requirements.txt."
}

$TrackerExe = if (Test-Path $VenvPythonW) { $VenvPythonW } else { $VenvPython }
$UserId = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

# 1. Každou minutu tiše kontrolovat pracovní Wi-Fi
$TrackerTaskName = "DochazkaSync-WifiTracker"
$TrackerAction = New-ScheduledTaskAction `
    -Execute $TrackerExe `
    -Argument "`"$EntryScript`" track" `
    -WorkingDirectory $ProjectRoot

$TrackerTrigger = New-ScheduledTaskTrigger `
    -Once `
    -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 1)

$TrackerSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 2)

$Principal = New-ScheduledTaskPrincipal -UserId $UserId -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TrackerTaskName `
    -Action $TrackerAction `
    -Trigger $TrackerTrigger `
    -Settings $TrackerSettings `
    -Principal $Principal `
    -Description "Každou minutu zaznamenává čas připojený k pracovní Wi-Fi pro dochazka-sync." `
    -Force | Out-Null

# 2. Denně zapsat souhrn do SharePoint Excelu a Outlook kalendáře
$SyncTaskName = "DochazkaSync-DailySync"
$SyncAction = New-ScheduledTaskAction `
    -Execute $VenvPython `
    -Argument "`"$EntryScript`" sync" `
    -WorkingDirectory $ProjectRoot

$SyncTrigger = New-ScheduledTaskTrigger -Daily -At $SyncTime

$SyncSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10)

Register-ScheduledTask `
    -TaskName $SyncTaskName `
    -Action $SyncAction `
    -Trigger $SyncTrigger `
    -Settings $SyncSettings `
    -Principal $Principal `
    -Description "Denně zapíše docházku (Wi-Fi + bonus, max 12 h) do Excelu na SharePointu a do Outlook kalendáře." `
    -Force | Out-Null

Write-Host "Úlohy úspěšně zaregistrovány:"
Write-Host "  - $TrackerTaskName (každou 1 minutu, skrytě přes $TrackerExe)"
Write-Host "  - $SyncTaskName (denně v $SyncTime přes $VenvPython)"
