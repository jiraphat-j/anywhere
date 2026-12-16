param(
    [string]$TaskName = "AnywhereMCP",
    [string]$EnvFile = "C:\ProgramData\anywhere\anywhere.env",
    [string]$WorkspaceDir = "C:\srv\workspace",
    [string]$StateDir = "C:\ProgramData\anywhere",
    [string]$PythonExe = "python",
    [string]$User = $env:USERNAME
)

$ErrorActionPreference = "Stop"

$scriptDir = $PSScriptRoot
$launcher = Join-Path $scriptDir "start-anywhere.ps1"
$envTemplate = Join-Path $scriptDir "anywhere.env.example"

if (-not (Test-Path -LiteralPath $launcher)) {
    throw "Missing launcher script: $launcher"
}

if (-not (Test-Path -LiteralPath $WorkspaceDir)) {
    New-Item -ItemType Directory -Path $WorkspaceDir -Force | Out-Null
}
if (-not (Test-Path -LiteralPath $StateDir)) {
    New-Item -ItemType Directory -Path $StateDir -Force | Out-Null
}
$logDir = Join-Path $StateDir "logs"
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}

if (-not (Test-Path -LiteralPath $EnvFile)) {
    if (Test-Path -LiteralPath $envTemplate) {
        Copy-Item -LiteralPath $envTemplate -Destination $EnvFile
        Write-Host "Created $EnvFile from template. Edit ANYWHERE_URL before connecting Gemini."
    } else {
        throw "Env file not found and template missing: $EnvFile"
    }
}

# Lock down StateDir (contains oauth.json and runtime.json) to target user, Administrators, and SYSTEM.
& icacls $StateDir /inheritance:r /grant:r "${User}:(OI)(CI)F" "BUILTIN\Administrators:(OI)(CI)F" "NT AUTHORITY\SYSTEM:(OI)(CI)F" | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Failed to apply ACLs to $StateDir"
}

$resolvedPy = (Get-Command $PythonExe -ErrorAction Stop).Source
$psExe = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$argList = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$launcher`" -EnvFile `"$EnvFile`" -PythonExe `"$resolvedPy`""

$action = New-ScheduledTaskAction -Execute $psExe -Argument $argList -WorkingDirectory $WorkspaceDir
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -StartWhenAvailable

$principal = New-ScheduledTaskPrincipal -UserId $User -LogonType S4U -RunLevel Highest

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName

Write-Host "Scheduled task '$TaskName' registered and started."
Write-Host "Check status with:"
Write-Host "  `$env:ANYWHERE_STATE_DIR='$StateDir'; `"$resolvedPy`" -m anywhere ctl status"
