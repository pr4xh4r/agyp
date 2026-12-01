# agyp — Windows 10/11 Native Installer (zero external dependencies)
param(
    [switch]$NoPath
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$InstallDir = Join-Path $env:LOCALAPPDATA "agyp"
$BinDir = Join-Path $env:USERPROFILE ".local\bin"
$ProfilesDir = Join-Path $env:USERPROFILE "agyp-profiles"

# Resolve Python 3.8+
$PythonCmd = $null
if (Get-Command py -ErrorAction SilentlyContinue) {
    try {
        & py -3 --version *> $null
        if ($LASTEXITCODE -eq 0) {
            $PythonCmd = "py -3"
        }
    } catch {}
}
if (-not $PythonCmd -and (Get-Command python -ErrorAction SilentlyContinue)) {
    $PythonCmd = "python"
}
if (-not $PythonCmd) {
    Write-Host "[!] Python 3.8+ not found. Install Python from python.org or winget install Python.Python.3.12" -ForegroundColor Red
    exit 1
}

$PyVersion = & cmd /c "$PythonCmd --version"
Write-Host "[*] Python found: $PyVersion" -ForegroundColor Cyan

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
New-Item -ItemType Directory -Force -Path $ProfilesDir | Out-Null

Write-Host "[*] Installing agyp to $InstallDir..."
Copy-Item -Force (Join-Path $ScriptDir "agyp_cli.py") (Join-Path $InstallDir "agyp_cli.py")

$DestPkg = Join-Path $InstallDir "agyp"
if (Test-Path $DestPkg) {
    Remove-Item -Recurse -Force $DestPkg
}
Copy-Item -Recurse -Force (Join-Path $ScriptDir "agyp") $DestPkg
Get-ChildItem -Path $DestPkg -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

# Create CMD & PowerShell launchers
$TargetCli = Join-Path $InstallDir "agyp_cli.py"
$CmdContent = "@echo off`r`n$PythonCmd `"$TargetCli`" %*`r`n"
Set-Content -Encoding Default -Path (Join-Path $BinDir "agyp.cmd") -Value $CmdContent
Set-Content -Encoding Default -Path (Join-Path $BinDir "agyp-cli.cmd") -Value $CmdContent

$Ps1Content = "& $PythonCmd `"$TargetCli`" @args`r`nexit `$LASTEXITCODE`r`n"
Set-Content -Encoding Utf8 -Path (Join-Path $BinDir "agyp.ps1") -Value $Ps1Content

if (-not $NoPath) {
    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $Entries = if ($UserPath) { $UserPath -split ";" | Where-Object { $_ -ne "" } } else { @() }
    $AlreadyInPath = $Entries | Where-Object { $_.TrimEnd("\") -ieq $BinDir.TrimEnd("\") }
    if (-not $AlreadyInPath) {
        $NewPath = if ($UserPath) { "$UserPath;$BinDir" } else { $BinDir }
        [Environment]::SetEnvironmentVariable("Path", $NewPath, "User")
        $env:PATH = "$BinDir;$env:PATH"
        Write-Host "[*] Added $BinDir to your User PATH (restart open terminals if needed)." -ForegroundColor Yellow
    }
}

$VersionLine = Select-String -Path (Join-Path $DestPkg "version.py") -Pattern 'VERSION = "([^"]+)"' | Select-Object -First 1
$Version = if ($VersionLine) { $VersionLine.Matches[0].Groups[1].Value } else { "?" }

Write-Host ""
Write-Host "[+] Antigravity Profiles v$Version installed successfully!" -ForegroundColor Green
Write-Host ""
Write-Host "Commands:"
Write-Host "  agyp                        - launch profile manager (interactive)"
Write-Host "  agyp next [--claude|--gemini] - auto-pick highest-quota profile"
Write-Host "  agyp <name> [args...]       - launch a named profile (isolated mode)"
Write-Host "  agyp list                   - list all profiles + 4-col quotas"
Write-Host "  agyp quota [--models]       - detailed 4-col & per-model quota view"
Write-Host "  agyp info <name>            - detailed profile info"
Write-Host "  agyp login <name>           - isolated verified OAuth sign-in"
Write-Host "  agyp doctor                 - verify agy.exe, Credential Manager & locks"
Write-Host "  agyp backup / restore       - non-secret zip backup & restore"
Write-Host "  agyp reset-auth <name>      - clear tokens -> force fresh login"
Write-Host ""
Write-Host "Profiles stored in: $ProfilesDir"
