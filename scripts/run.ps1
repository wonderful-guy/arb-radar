# Set up a virtual environment and start the dashboard. Written by Roman Baranov.
# Usage: scripts\run.ps1           demo, recorded data, no network
#        scripts\run.ps1 -Live     live, read-only public data
param([switch]$Live)
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")
if (-not (Test-Path ".venv")) { py -3 -m venv .venv }
& .venv\Scripts\python.exe -m pip install --quiet -e .
if ($Live) { & .venv\Scripts\arb-radar.exe serve }
else { & .venv\Scripts\arb-radar.exe serve --demo }
