param(
    [ValidateRange(1024, 1GB)][long]$LogMaxBytes = 10MB
)

$ErrorActionPreference = 'Continue'
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$logFolder = Join-Path $projectRoot 'logs'
$logPath = Join-Path $logFolder 'dashboard.log'
$logBackupCount = 5
$previewPath = Join-Path $projectRoot 'previews\live.png'
$configPath = Join-Path $projectRoot 'config.json'
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
New-Item -ItemType Directory -Path $logFolder -Force -ErrorAction Stop | Out-Null

function Write-DashboardLog {
    param([AllowEmptyString()][string]$Message)
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $Message"
    if (Test-Path -LiteralPath $logPath) {
        $logFile = Get-Item -LiteralPath $logPath -ErrorAction Stop
        if ($logFile.IsReadOnly) { throw "Dashboard log is read-only: $logPath" }
        $lineBytes = [System.Text.Encoding]::UTF8.GetByteCount($line + [Environment]::NewLine)
        # ponytail: keep complete entries; one oversized line may exceed the limit.
        if ($logFile.Length -gt 0 -and $logFile.Length + $lineBytes -gt $LogMaxBytes) {
            $oldest = "$logPath.$logBackupCount"
            if (Test-Path -LiteralPath $oldest) { Remove-Item -LiteralPath $oldest -ErrorAction Stop }
            for ($index = $logBackupCount - 1; $index -ge 1; $index--) {
                $source = "$logPath.$index"
                if (Test-Path -LiteralPath $source) {
                    Move-Item -LiteralPath $source -Destination "$logPath.$($index + 1)" -ErrorAction Stop
                }
            }
            Move-Item -LiteralPath $logPath -Destination "$logPath.1" -ErrorAction Stop
        }
    }
    $line | Out-File -LiteralPath $logPath -Encoding utf8 -Append -ErrorAction Stop
}

Write-DashboardLog "service-start wrapper-pid=$PID"
$exitCode = 1

if (-not (Test-Path -LiteralPath $python)) {
    Write-DashboardLog 'service-error Python environment is not installed'
} else {
    Push-Location $projectRoot
    try {
        & $python -m codex_eink --config $configPath run --preview $previewPath 2>&1 |
            ForEach-Object { Write-DashboardLog "$_" }
        $exitCode = $LASTEXITCODE
    } catch {
        Write-DashboardLog "service-error $($_.Exception.Message)"
        $exitCode = 1
    } finally {
        Pop-Location
    }
}

Write-DashboardLog "service-exit code=$exitCode"
exit $exitCode
