# Preview by default. Register only on explicit opt-in, under the current interactive user.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidatePattern('^[0-9]{8}$')][string]$StartDay,
    [switch]$Install
)
$ErrorActionPreference = 'Stop'
$null = [datetime]::ParseExact($StartDay, 'yyyyMMdd', [Globalization.CultureInfo]::InvariantCulture)
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$python = (Resolve-Path -LiteralPath (Join-Path $root '.venv/Scripts/python.exe')).Path
$arguments = "-B -m src.review_automation --start $StartDay --sync"
$name = 'AShareRelay-PostClose'
if (-not $Install) {
    Write-Output "Preview only. $name, 15:35 China Standard Time + logon, $arguments"
    return
}
if ((Get-TimeZone).Id -ne 'China Standard Time') { throw 'Task requires China Standard Time.' }
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $python -WorkingDirectory $root -Argument $arguments
$daily = New-ScheduledTaskTrigger -Daily -At ([datetime]::Today.AddHours(15).AddMinutes(35))
$login = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances Queue -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger @($daily, $login) -Principal $principal -Settings $settings
