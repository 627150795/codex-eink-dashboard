$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$venvPath = Join-Path $projectRoot '.venv'
$currentTask = Get-ScheduledTask -TaskName 'Codex E-Ink Dashboard' -ErrorAction SilentlyContinue
if ($currentTask.State -eq 'Running' -and $currentTask.Actions.Arguments -like "*$projectRoot*") {
    throw 'Stop Codex E-Ink Dashboard before updating its installed environment.'
}

$launcher = Get-Command py -ErrorAction SilentlyContinue
if ($launcher) {
    & $launcher.Source -3 -m venv $venvPath
} else {
    $python = Get-Command python -ErrorAction Stop
    & $python.Source -m venv $venvPath
}
if ($LASTEXITCODE -ne 0) { throw 'Python environment creation failed' }

$venvPython = Join-Path $venvPath 'Scripts\python.exe'
& $venvPython -m pip install -r (Join-Path $projectRoot 'requirements-windows.txt')
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed' }
# ponytail: install a fixed copy; source edits take effect only after an explicit reinstall.
& $venvPython -m pip install --no-deps --force-reinstall $projectRoot
if ($LASTEXITCODE -ne 0) { throw 'Dashboard installation failed' }
& $venvPython -m pip check
if ($LASTEXITCODE -ne 0) { throw 'Dependency verification failed' }
$runtime = & $venvPython -c 'import json,sys,codex_eink; print(json.dumps(dict(version=codex_eink.__version__,python=sys.version,package_path=codex_eink.__file__)))'
if ($LASTEXITCODE -ne 0) { throw 'Installed package verification failed' }
$manifest = $runtime | ConvertFrom-Json
$sourceCommit = if ((Test-Path -LiteralPath (Join-Path $projectRoot '.git')) -and (Get-Command git -ErrorAction SilentlyContinue)) { & git -C $projectRoot rev-parse HEAD } else { 'unversioned' }
$manifest | Add-Member -NotePropertyName source_commit -NotePropertyValue $sourceCommit
$manifest | Add-Member -NotePropertyName installed_at -NotePropertyValue (Get-Date -Format o)
$manifest | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $projectRoot 'deployment.json') -Encoding utf8

Write-Host ''
Write-Host 'Installed. Next run:'
Write-Host "  .\start.ps1 preview --resolution 212 104 --output previews/preview.png"
Write-Host "  .\start.ps1 probe"
Write-Host "  .\start.ps1 once"
