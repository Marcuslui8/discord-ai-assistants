# Register the office bridge in Windows Task Scheduler: starts hidden at logon, restarts on failure.
# Usage (in the office_bridge folder): powershell -ExecutionPolicy Bypass -File install_bridge.ps1
# (ASCII only on purpose: Windows PowerShell 5.1 misreads UTF-8 scripts without a BOM.)
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not (Test-Path "$here\bridge_config.json")) { throw "bridge_config.json not found. Copy bridge_config.example.json and fill it in first." }

$py = (& py -c "import sys; print(sys.executable)").Trim()
$pyw = Join-Path (Split-Path $py) "pythonw.exe"
if (-not (Test-Path $pyw)) { $pyw = $py }

$action = New-ScheduledTaskAction -Execute $pyw -Argument "`"$here\bridge.py`"" -WorkingDirectory $here
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -StartWhenAvailable
Register-ScheduledTask -TaskName "butler-agent office bridge" -TaskPath "\butler-agent\" `
    -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskPath "\butler-agent\" -TaskName "butler-agent office bridge"
Write-Host "Installed and started. Log file: $here\bridge.log"
