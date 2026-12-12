# register_worker_task.ps1 - run worker.py silently in the background at every log-on.
#   powershell -ExecutionPolicy Bypass -File .\register_worker_task.ps1
#   powershell -ExecutionPolicy Bypass -File .\register_worker_task.ps1 -Remove
param([switch]$Remove, [string]$TaskName = "FlightDealTrackerWorker")

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot

if ($Remove) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed scheduled task '$TaskName'."
    exit 0
}

$pythonw = Join-Path $root "venv\Scripts\pythonw.exe"   # pythonw = no console window
if (-not (Test-Path $pythonw)) { throw "venv not found - run setup.ps1 first." }

$action   = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$root\worker.py`"" -WorkingDirectory $root
$trigger  = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$trigger.Delay = "PT1M"                                  # wait 1 min after log-on for the network
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5) `
            -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description "Flight Deal Tracker background price checker" -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName

Write-Host "Registered and started '$TaskName'. It runs silently at every log-on." -ForegroundColor Green
Write-Host "Logs: $root\logs\worker.log   |   Remove with: .\register_worker_task.ps1 -Remove"
