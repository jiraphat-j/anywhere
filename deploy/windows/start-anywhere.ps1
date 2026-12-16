param(
    [string]$EnvFile = "C:\ProgramData\anywhere\anywhere.env",
    [string]$PythonExe = "python"
)

$ErrorActionPreference = "Stop"

if (Test-Path -LiteralPath $EnvFile) {
    Get-Content -LiteralPath $EnvFile -Encoding UTF8 | ForEach-Object {
        $line = $_.Trim()
        if ($line.Length -eq 0 -or $line.StartsWith("#")) {
            return
        }
        $idx = $line.IndexOf("=")
        if ($idx -lt 1) {
            return
        }
        $key = $line.Substring(0, $idx).Trim()
        $val = $line.Substring($idx + 1).Trim()
        if ($val.Length -ge 2) {
            if (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'"))) {
                $val = $val.Substring(1, $val.Length - 2)
            }
        }
        [Environment]::SetEnvironmentVariable($key, $val, "Process")
    }
}

$workspaceDir = [Environment]::GetEnvironmentVariable("ANYWHERE_ROOT", "Process")
if ([string]::IsNullOrWhiteSpace($workspaceDir)) {
    $workspaceDir = "C:\srv\workspace"
    [Environment]::SetEnvironmentVariable("ANYWHERE_ROOT", $workspaceDir, "Process")
}

$stateDir = [Environment]::GetEnvironmentVariable("ANYWHERE_STATE_DIR", "Process")
if ([string]::IsNullOrWhiteSpace($stateDir)) {
    $stateDir = "C:\ProgramData\anywhere"
    [Environment]::SetEnvironmentVariable("ANYWHERE_STATE_DIR", $stateDir, "Process")
}

if (-not (Test-Path -LiteralPath $workspaceDir)) {
    New-Item -ItemType Directory -Path $workspaceDir -Force | Out-Null
}
$logDir = Join-Path $stateDir "logs"
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}

$stdoutLog = Join-Path $logDir "anywhere.log"
$stderrLog = Join-Path $logDir "anywhere.err.log"

$repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$existingPyPath = [Environment]::GetEnvironmentVariable("PYTHONPATH", "Process")
if ([string]::IsNullOrWhiteSpace($existingPyPath)) {
    [Environment]::SetEnvironmentVariable("PYTHONPATH", $repoRoot, "Process")
} else {
    [Environment]::SetEnvironmentVariable("PYTHONPATH", "$repoRoot;$existingPyPath", "Process")
}
[Environment]::SetEnvironmentVariable("PYTHONUNBUFFERED", "1", "Process")

Set-Location -LiteralPath $workspaceDir

Write-Host "Starting Anywhere (workspace=$workspaceDir, state=$stateDir, log=$stdoutLog)..."
& $PythonExe -m anywhere --headless 1>> $stdoutLog 2>> $stderrLog
exit $LASTEXITCODE
