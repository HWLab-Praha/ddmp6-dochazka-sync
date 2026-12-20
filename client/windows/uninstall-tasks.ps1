$ErrorActionPreference = "Stop"

$TaskNames = @(
    "DochazkaSync-WifiTracker",
    "DochazkaSync-DailySync"
)

foreach ($TaskName in $TaskNames) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -ne $existing) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Odstraněna úloha: $TaskName"
    } else {
        Write-Host "Úloha neexistuje (přeskakuji): $TaskName"
    }
}
