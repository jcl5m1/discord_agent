# Starts the bot and the watchdog, and starts the bot again when it ends (#2775). Task Scheduler does not start a
# task again when its script ends with an error code. A bot that cannot start (no network after a boot, an error in
# the code) is tried again after 10 s, 20 s, 40 s ... 5 min. data\logs\run.log has each stop and the last output.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$env:PYTHONIOENCODING = "utf-8"
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
$logs = Join-Path $PSScriptRoot "data\logs"
$runLog = Join-Path $logs "run.log"
$errLog = Join-Path $logs "bot-stderr.log"
New-Item -ItemType Directory -Force -Path $logs | Out-Null

# A log that cannot be written must not stop the loop.
function Write-RunLog([string[]]$Lines) {
    try {
        if ((Test-Path $runLog) -and (Get-Item $runLog).Length -gt 1MB) {
            Move-Item -Force $runLog "$runLog.1"
        }
        Add-Content -Path $runLog -Value $Lines -Encoding UTF8
    }
    catch { }
}

$watchdog = $null
$wait = 10
try {
    while ($true) {
        $started = Get-Date
        $code = "not started"
        try {
            if (-not $watchdog -or $watchdog.HasExited) {
                $watchdog = Start-Process -FilePath $python -ArgumentList "-m", "harness.watchdog" -WorkingDirectory $PSScriptRoot -NoNewWindow -PassThru
            }
            $bot = Start-Process -FilePath $python -ArgumentList "-m", "harness.bot" -WorkingDirectory $PSScriptRoot -NoNewWindow -PassThru -RedirectStandardError $errLog
            $null = $bot.Handle  # without it, ExitCode is empty after the process ends
            $bot.WaitForExit()
            $code = $bot.ExitCode
        }
        catch {
            Write-RunLog "$(Get-Date -Format s) run.ps1: $($_.Exception.Message)"
        }
        $seconds = [int]((Get-Date) - $started).TotalSeconds
        if ($seconds -ge 600) { $wait = 10 }
        $tail = @(Get-Content $errLog -Tail 30 -Encoding UTF8 -ErrorAction SilentlyContinue)
        Write-RunLog (@("$(Get-Date -Format s) bot ended after $seconds s, exit code $code; next start in $wait s. Last output:") + $tail)
        Start-Sleep -Seconds $wait
        $wait = [Math]::Min($wait * 2, 300)
    }
}
finally {
    foreach ($process in @($bot, $watchdog)) {
        if ($process -and -not $process.HasExited) {
            & taskkill.exe /T /F /PID $process.Id | Out-Null
        }
    }
}
