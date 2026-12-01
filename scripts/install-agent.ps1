$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
if (-not (Test-Path '.venv\Scripts\python.exe')) {
    py -3.12 -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Install Python 3.12+ first.' }
}
& '.venv\Scripts\python.exe' -m pip install -r requirements.lock
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
& '.venv\Scripts\python.exe' -m pip install --no-deps -e .
if ($LASTEXITCODE -ne 0) { throw 'Agent installation failed.' }
& '.venv\Scripts\python.exe' scripts/install-agent.py --config (Join-Path (Get-Location) 'agent.yaml') --system
if ($LASTEXITCODE -ne 0) { throw 'Service installation requires an administrator PowerShell session.' }
