[CmdletBinding()]
param(
    [string]$TaskName = "TypeWhisperOpenAIBridge",
    [string]$BridgeHealthUrl = "http://127.0.0.1:8979/health"
)

$ErrorActionPreference = "Continue"

function Invoke-LoopbackGet {
    param([string]$Uri, [hashtable]$Headers = @{}, [int]$TimeoutSec = 3)
    $params = @{
        Uri = $Uri
        TimeoutSec = $TimeoutSec
        UseBasicParsing = $true
    }
    if ($Headers.Count -gt 0) {
        $params["Headers"] = $Headers
    }
    if ($PSVersionTable.PSVersion.Major -ge 6) {
        $params["NoProxy"] = $true
    }
    return Invoke-WebRequest @params
}

function Read-HttpErrorResponse {
    param($ErrRecord)
    $ex = $ErrRecord.Exception
    if ($ex -is [System.Net.WebException] -and $ex.Response) {
        $code = [int]$ex.Response.StatusCode
        $reader = New-Object System.IO.StreamReader($ex.Response.GetResponseStream())
        $body = $reader.ReadToEnd()
        $reader.Dispose()
        return @{ Code = $code; Body = $body }
    }
    if ($ex.Response -and $ex.Response.StatusCode) {
        $code = [int]$ex.Response.StatusCode
        $body = if ($ErrRecord.ErrorDetails) { $ErrRecord.ErrorDetails.Message } else { "" }
        return @{ Code = $code; Body = $body }
    }
    return $null
}

$bridgeScript = Join-Path $PSScriptRoot "bridge.py"
$scriptMatch = [regex]::Escape($bridgeScript)

Write-Output "=== Scheduled Task ==="
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($task) {
    $info = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction SilentlyContinue
    Write-Output "Task: $TaskName | State=$($task.State) | LastRunTime=$($info.LastRunTime) | LastTaskResult=$($info.LastTaskResult)"
} else {
    Write-Output "Task: $TaskName | NOT REGISTERED"
}

Write-Output "=== Bridge Process ==="
$procs = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe' OR Name='pyw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and ($_.CommandLine -match $scriptMatch) }
if ($procs) {
    foreach ($p in $procs) {
        Write-Output "PID=$($p.ProcessId) | Name=$($p.Name) | Cmd=$($p.CommandLine)"
    }
} else {
    Write-Output "Bridge process: NOT RUNNING"
}

Write-Output "=== TypeWhisper Upstream API ==="
$discPath = Join-Path $env:LOCALAPPDATA "TypeWhisper-WinUI\api-discovery.json"
if (Test-Path -LiteralPath $discPath) {
    $disc = Get-Content -LiteralPath $discPath -Raw | ConvertFrom-Json
    $baseUrl = if ($disc.base_url) { $disc.base_url.TrimEnd('/') } elseif ($disc.port) { "http://$(if ($disc.host) { $disc.host } else { '127.0.0.1' }):$($disc.port)" } else { $null }
    if ($baseUrl) {
        $twUrl = "$baseUrl/v1/status"
        $headers = @{}
        if ($disc.token) {
            $headers["Authorization"] = "Bearer $($disc.token)"
        }
        try {
            $twResp = Invoke-LoopbackGet -Uri $twUrl -Headers $headers -TimeoutSec 3
            Write-Output "TypeWhisper ($twUrl): HTTP $([int]$twResp.StatusCode)"
            Write-Output $twResp.Content
        } catch {
            $parsed = Read-HttpErrorResponse $_
            if ($parsed) {
                Write-Output "TypeWhisper ($twUrl): HTTP $($parsed.Code)"
                if ($parsed.Body) { Write-Output $parsed.Body }
            } else {
                Write-Output "TypeWhisper ($twUrl): UNREACHABLE ($($_.Exception.Message))"
            }
        }
    } else {
        Write-Output "Discovery file is missing base_url and port: $discPath"
    }
} else {
    Write-Output "Discovery file missing: $discPath"
}

Write-Output "=== Bridge Health ==="
try {
    $bResp = Invoke-LoopbackGet -Uri $BridgeHealthUrl -TimeoutSec 3
    Write-Output "Bridge ($BridgeHealthUrl): HTTP $([int]$bResp.StatusCode)"
    Write-Output $bResp.Content
} catch {
    $parsed = Read-HttpErrorResponse $_
    if ($parsed) {
        Write-Output "Bridge ($BridgeHealthUrl): HTTP $($parsed.Code)"
        if ($parsed.Body) { Write-Output $parsed.Body }
    } else {
        Write-Output "Bridge ($BridgeHealthUrl): UNREACHABLE ($($_.Exception.Message))"
    }
}
