<#
.SYNOPSIS
    Skydyve for Windows Installer (compiled PE64 .exe bundle or Python source).
.EXAMPLE
    .\install.ps1
    .\install.ps1 -Yes -NonInteractive
#>
[CmdletBinding()]
param(
    [switch]$Yes,
    [switch]$NonInteractive,
    [switch]$NoDeps,
    [switch]$NoOcrDeps,
    [switch]$NoVoiceDeps,
    [switch]$NoSkills,
    [switch]$NoAutostart,
    [switch]$NoModifyPath,
    [string[]]$Agent = @(),
    [string]$Dir = ""
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$DataDir = if ($Dir) { $Dir } else { Join-Path $env:LOCALAPPDATA "Skydyve" }
$BinDir = Join-Path $DataDir "bin"
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null

$DistBundle = Join-Path $ScriptDir "dist\skydyve"
$CompiledExe = Join-Path $DistBundle "skydyve.exe"

if (Test-Path $CompiledExe) {
    Write-Host "[Skydyve] Installing compiled Windows binaries from $DistBundle -> $BinDir"
    Copy-Item -Path (Join-Path $DistBundle "*") -Destination $BinDir -Recurse -Force
    $Launcher = Join-Path $BinDir "skydyve.exe"
    $InstallArgs = @("install", "--plain")
} else {
    Write-Host "[Skydyve] Compiled dist\skydyve\skydyve.exe not found; using Python source installation."
    $Python = Get-Command python -ErrorAction SilentlyContinue
    if (-not $Python -and -not $NoDeps) {
        $Winget = Get-Command winget -ErrorAction SilentlyContinue
        if ($Winget) {
            Write-Host "[Skydyve] Installing Python 3.12 via winget..."
            & winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
            $Python = Get-Command python -ErrorAction SilentlyContinue
        }
    }
    if (-not $Python) {
        throw "Python 3.10+ is required when installing from source without precompiled dist\skydyve\skydyve.exe."
    }
    & $Python.Source -m pip install --user --no-build-isolation --quiet $ScriptDir
    $Launcher = $Python.Source
    $InstallArgs = @("-m", "skydyve", "install", "--plain")
}

if ($Yes) { $InstallArgs += "-y" }
if ($NonInteractive) { $InstallArgs += "--non-interactive" }
if ($NoSkills) { $InstallArgs += "--no-skills" }
if ($NoAutostart) { $InstallArgs += "--no-autostart" }
if ($NoModifyPath) { $InstallArgs += "--no-modify-path" }
foreach ($a in $Agent) {
    $InstallArgs += @("-a", $a)
}

Write-Host "[Skydyve] Configuring User PATH, login autostart, MCP clients, and global SKILL.md..."
& $Launcher @InstallArgs

Write-Host "[Skydyve] Running doctor check..."
if ($Launcher -like "*skydyve.exe") {
    & $Launcher doctor
} else {
    & $Launcher -m skydyve doctor
}
Write-Host "[Skydyve] Installation complete."
