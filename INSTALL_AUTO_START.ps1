$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
$brokerRoot = if ($env:SHOONYA_PROJECT_DIR) {
    $env:SHOONYA_PROJECT_DIR
} else {
    Join-Path $projectRoot '..\SHOONYA PAPER'
}
$brokerPython = Join-Path $brokerRoot '.venv\Scripts\python.exe'
$python = if ($env:STRATEGY_PYTHON) {
    $env:STRATEGY_PYTHON
} elseif (Test-Path -LiteralPath $repoPython -PathType Leaf) {
    $repoPython
} else {
    $brokerPython
}
$runner = Join-Path $projectRoot 'auto_runner.py'
$taskName = if ($env:STRATEGY_TASK_NAME) {
    $env:STRATEGY_TASK_NAME
} else {
    'Opening Straddle Paper Strategy'
}

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Python interpreter is missing: $python"
}
if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) {
    throw "Automatic runner is missing: $runner"
}

$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $python -Argument ('-u "{0}"' -f $runner) -WorkingDirectory $projectRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -StartWhenAvailable -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$task = New-ScheduledTask -Action $action -Trigger $trigger -Principal $principal -Settings $settings

Register-ScheduledTask -TaskName $taskName -InputObject $task -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
Get-ScheduledTask -TaskName $taskName | Select-Object TaskName, State
