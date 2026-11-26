$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
& (Join-Path $root 'backend/.venv/Scripts/python.exe') (Join-Path $PSScriptRoot 'local_services.py') start
exit $LASTEXITCODE
