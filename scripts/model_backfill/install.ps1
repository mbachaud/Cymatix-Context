# Puts one backfill job on this PC: the program, a desktop icon, and a task that carries on after a restart.
# It starts nothing. Safe to run again: an existing job.json and all saved text stay.
#
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Folder D:\backfill -JobFile my-job.json
param(
    [Parameter(Mandatory)] [string] $Folder,
    [Parameter(Mandatory)] [string] $JobFile,
    [string] $Python = (Get-Command python.exe).Source,
    [string] $Icon = '',
    [string] $ShortcutName = 'Cymatix Backfill'
)
$ErrorActionPreference = 'Stop'
$pythonw = & $Python -c "import sys, pathlib, tkinter; print(pathlib.Path(sys.executable).with_name('pythonw.exe'))"
if (-not (Test-Path -LiteralPath $pythonw)) { throw "No pythonw.exe with tkinter beside $Python" }
$spec = Get-Content -Raw -LiteralPath $JobFile | ConvertFrom-Json
$app = Join-Path $Folder 'app'
$job = Join-Path $Folder 'job'
New-Item -ItemType Directory -Force -Path $app, $job | Out-Null
# The task runs what lies here, so other accounts on this PC may not change it. Not the whole folder: a model
# folder beside it may hold hard links, which share their permissions with the originals.
foreach ($dir in $app, $job) {
    if ((Get-Acl -LiteralPath $dir).Owner -notin "$env:USERDOMAIN\$env:USERNAME", 'BUILTIN\Administrators') { throw "$dir belongs to another account" }
    $acl = New-Object System.Security.AccessControl.DirectorySecurity      # empty, so that nothing set earlier stays
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($who in [Security.Principal.WindowsIdentity]::GetCurrent().User.Value, 'S-1-5-18', 'S-1-5-32-544') {
        $sid = New-Object Security.Principal.SecurityIdentifier $who
        $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule $sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow'))
    }
    (Get-Item -LiteralPath $dir).SetAccessControl($acl)
}
foreach ($name in 'backfill.py', 'window.py', 'prompts.py') { Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $app -Force }
if ($Icon) { Copy-Item -LiteralPath $Icon -Destination (Join-Path $app 'icon.ico') -Force }
if (-not (Test-Path -LiteralPath (Join-Path $job 'job.json'))) { Copy-Item -LiteralPath $JobFile -Destination (Join-Path $job 'job.json') }

# Every ten minutes while you are signed in: a run that is not needed, or already there, ends at once.
$action = New-ScheduledTaskAction -Execute $pythonw -Argument "-X utf8 `"$app\backfill.py`" run `"$job`"" -WorkingDirectory $app
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 10)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -Priority 5
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
$old = Get-ScheduledTask -TaskName $spec.task -ErrorAction SilentlyContinue
if (-not $old -or $old.State -ne 'Running') {
    $on = $old -and $old.State -ne 'Disabled'
    Register-ScheduledTask -TaskName $spec.task -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force `
        -Description 'Carries on the Cymatix model backfill after a restart or crash. On only while a backfill is under way.' | Out-Null
    if (-not $on) { Disable-ScheduledTask -TaskName $spec.task | Out-Null }
}

$link = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) "$ShortcutName.lnk"))
$link.TargetPath = $pythonw
$link.Arguments = "-X utf8 `"$app\window.py`" `"$job`""
$link.WorkingDirectory = $app
$link.Description = 'Progress of the model backfill, with Pause and Resume'
if ($Icon) { $link.IconLocation = Join-Path $app 'icon.ico' }
$link.Save()
Get-ScheduledTask -TaskName $spec.task | Select-Object TaskName, State | Format-List
$link.FullName
