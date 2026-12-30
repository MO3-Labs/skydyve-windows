<#
.SYNOPSIS
    Build skydyve.exe + skydyve-daemon.exe natively on Windows using PyInstaller.
#>
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Push-Location $Root
try {
    python -m pip install --upgrade pyinstaller
    python -m PyInstaller --noconfirm --clean build/skydyve.spec
    Write-Host "Built: $Root\dist\skydyve\skydyve.exe and skydyve-daemon.exe"
} finally {
    Pop-Location
}
