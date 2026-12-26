[CmdletBinding()]
param(
    [string]$TaskName = "TypeWhisperOpenAIBridge",
    [string]$BridgeHost = "127.0.0.1",
    [int]$BridgePort = 8979,
    [string]$PythonwPath = ""
)

$ErrorActionPreference = "Stop"

$repoDir = $PSScriptRoot
$bridgeScript = Join-Path $repoDir "bridge.py"
if (-not (Test-Path -LiteralPath $bridgeScript)) {
    throw "bridge.py not found at '$bridgeScript'."
}

function Resolve-PythonwPath {
    param([string]$ExplicitPath)

    if ($ExplicitPath) {
        if (-not (Test-Path -LiteralPath $ExplicitPath)) {
            throw "Specified PythonwPath not found: '$ExplicitPath'."
        }
        return (Resolve-Path -LiteralPath $ExplicitPath).Path
    }

    $candidates = New-Object System.Collections.Generic.List[string]

    foreach ($cmd in (Get-Command pythonw.exe -All -ErrorAction SilentlyContinue)) {
        if ($cmd.Source -and ($cmd.Source -notlike "*\WindowsApps\*")) {
            $candidates.Add($cmd.Source)
        }
    }

    $searchRoots = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python"),
        (Join-Path $env:ProgramFiles "Python"),
        $env:ProgramFiles
    )
    foreach ($root in $searchRoots) {
        if (-not ($root -and (Test-Path -LiteralPath $root))) { continue }
        $dirs = Get-ChildItem -LiteralPath $root -Directory -Filter "Python3*" -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending
        foreach ($d in $dirs) {
            $exe = Join-Path $d.FullName "pythonw.exe"
            if (Test-Path -LiteralPath $exe) {
                $candidates.Add($exe)
            }
        }
    }

    foreach ($c in $candidates) {
        if (Test-Path -LiteralPath $c) {
            return $c
        }
    }

    $pyw = Get-Command pyw.exe -ErrorAction SilentlyContinue
    if ($pyw -and $pyw.Source) {
        return $pyw.Source
    }

    throw "pythonw.exe / pyw.exe not found. Install Python 3.10+ or pass -PythonwPath."
}

function Invoke-LoopbackGet {
    param([string]$Uri, [int]$TimeoutSec = 2)
    $params = @{
        Uri = $Uri
        TimeoutSec = $TimeoutSec
        UseBasicParsing = $true
    }
    if ($PSVersionTable.PSVersion.Major -ge 6) {
        $params["NoProxy"] = $true
    }
    return Invoke-WebRequest @params
}

$pythonw = Resolve-PythonwPath -ExplicitPath $PythonwPath
$healthUrl = "http://${BridgeHost}:${BridgePort}/health"
$scriptMatch = [regex]::Escape($bridgeScript)

# Stop existing task and lingering bridge process started from this repo.
$existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existingTask) {
    if ($existingTask.State -eq "Running") {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 500
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}

$existingProcs = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe' OR Name='pyw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and ($_.CommandLine -match $scriptMatch) }
foreach ($p in $existingProcs) {
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
}
if ($existingProcs) {
    Start-Sleep -Milliseconds 500
}

$argList = "`"$bridgeScript`" --host $BridgeHost --port $BridgePort"
$userId = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction `
    -Execute $pythonw `
    -Argument $argList `
    -WorkingDirectory $repoDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $userId
$principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Description "Local OpenAI-compatible STT HTTP bridge for TypeWhisper (${BridgeHost}:${BridgePort})." `
    -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName
Write-Output "Registered and started Scheduled Task '$TaskName' using '$pythonw'."

$responded = $false
$statusCode = $null
$bodyText = $null
for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Milliseconds 500
    try {
        $resp = Invoke-LoopbackGet -Uri $healthUrl -TimeoutSec 2
        $statusCode = [int]$resp.StatusCode
        $bodyText = $resp.Content
        $responded = $true
        break
    } catch [System.Net.WebException] {
        if ($_.Exception.Response) {
            $statusCode = [int]$_.Exception.Response.StatusCode
            $reader = New-Object System.IO.StreamReader($_.Exception.Response.GetResponseStream())
            $bodyText = $reader.ReadToEnd()
            $reader.Dispose()
            $responded = $true
            break
        }
    } catch {
        if ($_.Exception.Response -and $_.Exception.Response.StatusCode) {
            $statusCode = [int]$_.Exception.Response.StatusCode
            $bodyText = if ($_.ErrorDetails) { $_.ErrorDetails.Message } else { "" }
            $responded = $true
            break
        }
    }
}

if (-not $responded) {
    throw "Bridge did not respond on $healthUrl within 10 seconds. Check %LOCALAPPDATA%\typewhisper-openai-bridge\bridge.log."
}

Write-Output "Bridge health ($healthUrl): HTTP $statusCode"
Write-Output $bodyText
if ($statusCode -ne 200) {
    Write-Warning "Bridge is running, but TypeWhisper upstream reported non-200 status (HTTP $statusCode)."
}
