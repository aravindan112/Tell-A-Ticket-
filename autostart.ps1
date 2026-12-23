# Keeps the ticket bot running: starts it when you sign in to Windows and again within a minute if it ever stops.
#   Turn on:   powershell -ExecutionPolicy Bypass -File autostart.ps1
#   Turn off:  powershell -ExecutionPolicy Bypass -File autostart.ps1 -Off
param([switch]$Off)
$ErrorActionPreference = 'Stop'
$name = 'Ticket bot'

if ($Off) {
    Stop-ScheduledTask -TaskName $name
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
    "The bot is stopped and won't start by itself any more."
    return
}

$me = "$env:USERDOMAIN\$env:USERNAME"
# uvw has no window. pythonw from .venv opens one, and closing that window would stop the bot
$uvw = (Get-Command uvw.exe).Source
$action = New-ScheduledTaskAction -Execute $uvw -Argument 'run --no-sync bot.py --log' -WorkingDirectory $PSScriptRoot
$signIn = New-ScheduledTaskTrigger -AtLogOn -User $me
# a second start is ignored while the bot runs, so this only matters after a crash
$again = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit 0 -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$who = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger $signIn, $again -Settings $settings -Principal $who -Force | Out-Null
"The bot now starts by itself. Its messages are in bot.log."
