# Windows version of build_wheelhouse.sh. Run on a machine WITH internet, same Python version as the target.
#   On the offline machine:  pip install --no-index --find-links wheelhouse -r requirements.txt
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")
python -m pip download -r requirements.txt -d wheelhouse
python -m pip wheel . -w wheelhouse --no-deps
Write-Host "Wheelhouse ready: $((Get-ChildItem wheelhouse).Count) files"
