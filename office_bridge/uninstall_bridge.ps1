Stop-ScheduledTask -TaskPath "\butler-agent\" -TaskName "butler-agent office bridge" -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskPath "\butler-agent\" -TaskName "butler-agent office bridge" -Confirm:$false
Write-Host "Removed."
