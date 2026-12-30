<#
.SYNOPSIS
    Skydyve for Windows Installer (remote one-liner, precompiled PE64 .exe release, or local source).
.EXAMPLE
    irm https://raw.githubusercontent.com/MO3-Labs/skydyve-windows/main/install.ps1 | iex
    & ([scriptblock]::Create((irm https://raw.githubusercontent.com/MO3-Labs/skydyve-windows/main/install.ps1))) -Yes -NonInteractive
    .\install.ps1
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
    [switch]$FromSource,
    [string[]]$Agent = @(),
    [string]$Dir = "",
    [string]$Repo = "https://github.com/MO3-Labs/skydyve-windows.git",
    [string]$Ref = "main"
)

$ErrorActionPreference = "Stop"

$RawScriptPath = $MyInvocation.MyCommand.Path
$ScriptDir = if ($RawScriptPath) { Split-Path -Parent $RawScriptPath } else { "" }
$DataDir = if ($Dir) { $Dir } else { Join-Path $env:LOCALAPPDATA "Skydyve" }
$BinDir = Join-Path $DataDir "bin"
$AppDir = Join-Path $DataDir "app"
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null

$LocalDistBundle = if ($ScriptDir) { Join-Path $ScriptDir "dist\skydyve" } else { "" }
$LocalCompiledExe = if ($LocalDistBundle) { Join-Path $LocalDistBundle "skydyve.exe" } else { "" }
$LocalPyproject = if ($ScriptDir) { Join-Path $ScriptDir "pyproject.toml" } else { "" }

$RepoWebBase = ($Repo -replace '\.git$', '').TrimEnd('/')
$ReleaseZipUrl = "$RepoWebBase/releases/latest/download/skydyve-win64.zip"

$Launcher = ""
$InstallArgs = @()

if (-not $FromSource -and $LocalCompiledExe -and (Test-Path $LocalCompiledExe)) {
    Write-Host "[Skydyve] Installing local compiled Windows binaries from $LocalDistBundle -> $BinDir"
    Copy-Item -Path (Join-Path $LocalDistBundle "*") -Destination $BinDir -Recurse -Force
    $Launcher = Join-Path $BinDir "skydyve.exe"
    $InstallArgs = @("install", "--plain")
} elseif (-not $FromSource) {
    $TmpZip = Join-Path ([System.IO.Path]::GetTempPath()) "skydyve-win64-$([System.Guid]::NewGuid().ToString('N').Substring(0,8)).zip"
    try {
        Write-Host "[Skydyve] Checking precompiled Windows PE64 release ($ReleaseZipUrl)..."
        Invoke-WebRequest -Uri $ReleaseZipUrl -OutFile $TmpZip -UseBasicParsing -ErrorAction Stop
        Write-Host "[Skydyve] Extracting precompiled skydyve.exe + skydyve-daemon.exe -> $BinDir"
        Expand-Archive -Path $TmpZip -DestinationPath $BinDir -Force
        $NestedExe = Join-Path $BinDir "skydyve\skydyve.exe"
        if ((Test-Path $NestedExe) -and -not (Test-Path (Join-Path $BinDir "skydyve.exe"))) {
            Copy-Item -Path (Join-Path $BinDir "skydyve\*") -Destination $BinDir -Recurse -Force
            Remove-Item -Path (Join-Path $BinDir "skydyve") -Recurse -Force
        }
        if (Test-Path (Join-Path $BinDir "skydyve.exe")) {
            $Launcher = Join-Path $BinDir "skydyve.exe"
            $InstallArgs = @("install", "--plain")
        }
    } catch {
        Write-Host "[Skydyve] Precompiled release unavailable ($($_.Exception.Message)); falling back to Python source install."
    } finally {
        if (Test-Path $TmpZip) { Remove-Item -Path $TmpZip -Force -ErrorAction SilentlyContinue }
    }
}

if (-not $Launcher) {
    $SourceDir = ""
    if ($LocalPyproject -and (Test-Path $LocalPyproject)) {
        $SourceDir = $ScriptDir
    } else {
        $Git = Get-Command git -ErrorAction SilentlyContinue
        if ($Git) {
            if (Test-Path (Join-Path $AppDir ".git")) {
                Write-Host "[Skydyve] Updating checkout in $AppDir ($Ref)..."
                & $Git.Source -C $AppDir fetch --depth 1 origin $Ref
                & $Git.Source -C $AppDir checkout -f FETCH_HEAD
            } else {
                if (Test-Path $AppDir) { Remove-Item -Path $AppDir -Recurse -Force }
                Write-Host "[Skydyve] Cloning $Repo ($Ref) -> $AppDir..."
                & $Git.Source clone --depth 1 --branch $Ref $Repo $AppDir
            }
            $SourceDir = $AppDir
        } else {
            $ArchiveUrl = "$RepoWebBase/archive/refs/heads/$Ref.zip"
            $TmpSrcZip = Join-Path ([System.IO.Path]::GetTempPath()) "skydyve-src-$([System.Guid]::NewGuid().ToString('N').Substring(0,8)).zip"
            $TmpSrcOut = Join-Path ([System.IO.Path]::GetTempPath()) "skydyve-src-$([System.Guid]::NewGuid().ToString('N').Substring(0,8))"
            try {
                Write-Host "[Skydyve] git not found; downloading source archive from $ArchiveUrl..."
                Invoke-WebRequest -Uri $ArchiveUrl -OutFile $TmpSrcZip -UseBasicParsing
                Expand-Archive -Path $TmpSrcZip -DestinationPath $TmpSrcOut -Force
                $Extracted = Get-ChildItem -Path $TmpSrcOut -Directory | Select-Object -First 1
                if (-not $Extracted) { throw "Failed to extract source archive from $ArchiveUrl" }
                if (Test-Path $AppDir) { Remove-Item -Path $AppDir -Recurse -Force }
                Move-Item -Path $Extracted.FullName -Destination $AppDir
                $SourceDir = $AppDir
            } finally {
                if (Test-Path $TmpSrcZip) { Remove-Item -Path $TmpSrcZip -Force -ErrorAction SilentlyContinue }
                if (Test-Path $TmpSrcOut) { Remove-Item -Path $TmpSrcOut -Recurse -Force -ErrorAction SilentlyContinue }
            }
        }
    }

    $Python = Get-Command python -ErrorAction SilentlyContinue
    if (-not $Python -and -not $NoDeps) {
        $Winget = Get-Command winget -ErrorAction SilentlyContinue
        if ($Winget) {
            Write-Host "[Skydyve] Installing Python 3.12 via winget..."
            & winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
            $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
            $Python = Get-Command python -ErrorAction SilentlyContinue
        }
    }
    if (-not $Python) {
        throw "Python 3.10+ is required when installing from source. Install Python or omit -FromSource to use precompiled binaries."
    }

    Write-Host "[Skydyve] Installing Python package from $SourceDir..."
    & $Python.Source -m pip install --user --no-build-isolation --quiet $SourceDir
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
