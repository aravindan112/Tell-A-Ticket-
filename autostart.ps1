# Keeps the ticket bot running: starts it when you sign in to Windows and again within a minute if it ever stops.
# alive.py looks every three minutes whether it works, and tells the super admins on Telegram if not.
#   Start or restart:  powershell -ExecutionPolicy Bypass -File autostart.ps1
#   Stop for good:     powershell -ExecutionPolicy Bypass -File autostart.ps1 -Off
param([switch]$Off)
$ErrorActionPreference = 'Stop'
$name = 'Ticket bot'
$check = 'Ticket bot alive check'

Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
# that ends only uvw; the bot it started would carry on
Get-CimInstance Win32_Process -Filter "Name='python.exe' AND CommandLine LIKE '%bot.py --log%'" |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

if ($Off) {
    $name, $check | ForEach-Object { Unregister-ScheduledTask -TaskName $_ -Confirm:$false -ErrorAction SilentlyContinue }
    Remove-Item "$PSScriptRoot\alive.json" -ErrorAction SilentlyContinue  # or the next start would report the time in between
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
# without -Priority 4 Windows gives a task less processor, disk and memory than other programs, and the dashboard freezes when the PC is busy
$settings = New-ScheduledTaskSettingsSet -Priority 4 -MultipleInstances IgnoreNew -ExecutionTimeLimit 0 -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$who = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger $signIn, $again -Settings $settings -Principal $who -Force | Out-Null
Start-ScheduledTask -TaskName $name

$look = New-ScheduledTaskAction -Execute $uvw -Argument 'run --no-sync alive.py' -WorkingDirectory $PSScriptRoot
$often = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(3) -RepetitionInterval (New-TimeSpan -Minutes 3)
$settings.ExecutionTimeLimit = 'PT2M'
Register-ScheduledTask -TaskName $check -Action $look -Trigger $signIn, $often -Settings $settings -Principal $who -Force | Out-Null

foreach ($second in 1..60) {
    Start-Sleep 1
    try { Invoke-WebRequest http://127.0.0.1:8000/static/icon.svg -UseBasicParsing -TimeoutSec 2 | Out-Null } catch { continue }
    "The bot and dashboard are running, and start by themselves from now on. Messages are in bot.log."
    return
}
"The dashboard hasn't answered for a minute. Look at the end of bot.log."
exit 1
