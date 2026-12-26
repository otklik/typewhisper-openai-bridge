[CmdletBinding()]
param(
    [string]$TaskName = "TypeWhisperOpenAIBridge"
)

$ErrorActionPreference = "Stop"

$bridgeScript = Join-Path $PSScriptRoot "bridge.py"
$scriptMatch = [regex]::Escape($bridgeScript)

$existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existingTask) {
    if ($existingTask.State -eq "Running") {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 500
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Output "Removed Scheduled Task '$TaskName'."
} else {
    Write-Output "Scheduled Task '$TaskName' is not registered."
}

$procs = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe' OR Name='pyw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and ($_.CommandLine -match $scriptMatch) }
if ($procs) {
    foreach ($p in $procs) {
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        Write-Output "Stopped bridge process PID $($p.ProcessId)."
    }
} else {
    Write-Output "No running bridge process found."
}
