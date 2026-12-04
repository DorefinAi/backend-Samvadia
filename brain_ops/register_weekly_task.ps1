# Registers the weekly brain training with Windows Task Scheduler (not WSL cron): every Sunday 02:00, it runs
#   wsl.exe -d <Distro> -- bash -lc "source ~/.vartmaan_env && <repo>/backend/brain_ops/weekly_retrain.sh"
# ~/.vartmaan_env (inside WSL) exports DATABASE_URL and optionally ALERT_CMD; no secret is written here.
#   powershell -ExecutionPolicy Bypass -File register_weekly_task.ps1 -Distro Ubuntu-24.04 -Script /home/me/samvadia/backend/brain_ops/weekly_retrain.sh
# Brain phase 1: do not register this until BRAIN_TRAINING_ENABLED is turned on.
param(
  [Parameter(Mandatory = $true)][string]$Distro,
  [Parameter(Mandatory = $true)][string]$Script,
  [string]$TaskName = "Samvadia brain weekly training",
  [string]$At = "02:00"
)
$command = "source ~/.vartmaan_env && $Script"
$action = New-ScheduledTaskAction -Execute "wsl.exe" -Argument "-d $Distro -- bash -lc `"$command`""
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 6)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host "Registered '$TaskName': Sundays $At -> wsl.exe -d $Distro -- bash -lc `"$command`""
