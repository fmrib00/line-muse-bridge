# LINE <-> Muse bridge: Windows installer (also used to upgrade).
#
#   From a downloaded copy: double-click install.cmd
#   Or in PowerShell:       powershell -ExecutionPolicy Bypass -File scripts\windows\install.ps1
#   One line from the web:  irm <raw URL of this file> | iex      (set $env:LMB_SOURCE_ZIP first if needed)
#
# What it does:
#   1. finds Python 3.11+ (installs it with winget for this user if missing)
#   2. copies the program to %LOCALAPPDATA%\LineMuseBridge (your settings in data\ are kept)
#   3. creates a virtual environment and installs the dependencies (incl. muse-cli)
#   4. starts the bridge now and at every Windows logon (Task Scheduler, hidden)
#   5. adds a desktop shortcut and opens the setup page
# No administrator rights needed.

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$AppName    = "LineMuseBridge"
$TaskName   = "LineMuseBridge"
$InstallDir = Join-Path $env:LOCALAPPDATA $AppName
$SetupUrl   = "http://127.0.0.1:8765/"
$SourceZip  = $env:LMB_SOURCE_ZIP
if (-not $SourceZip) { $SourceZip = "https://github.com/fmrib00/line-muse-bridge/archive/refs/heads/main.zip" }

function Say($text)  { Write-Host "==> $text" -ForegroundColor Cyan }
function Fail($text) { Write-Host ""; Write-Host "ERROR: $text" -ForegroundColor Red; throw $text }

function Test-Python($exe, $extra) {
    try {
        $out = & $exe @extra -c "import sys; print(sys.executable if sys.version_info >= (3, 11) else '')" 2>$null
        if ($LASTEXITCODE -eq 0 -and $out -and (Test-Path $out.Trim())) { return $out.Trim() }
    } catch {}
    return $null
}

function Find-Python {
    $p = Test-Python "py" @("-3"); if ($p) { return $p }
    $p = Test-Python "python" @();  if ($p -and $p -notlike "*WindowsApps*") { return $p }
    $found = Get-ChildItem -Path "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe", "$env:ProgramFiles\Python3*\python.exe" -ErrorAction SilentlyContinue |
             Sort-Object FullName -Descending
    foreach ($f in $found) { $p = Test-Python $f.FullName @(); if ($p) { return $p } }
    return $null
}

# ---- 1. Python ---------------------------------------------------------------------------
Say "Looking for Python 3.11 or newer"
$Python = Find-Python
if (-not $Python) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Fail "Python 3.11+ is not installed and winget is not available. Install Python from https://www.python.org/downloads/windows/ (tick 'Add python.exe to PATH'), then run this installer again."
    }
    Say "Installing Python 3.12 for this user (winget)"
    winget install --id Python.Python.3.12 -e --scope user --silent --accept-package-agreements --accept-source-agreements | Out-Host
    $Python = Find-Python
    if (-not $Python) { Fail "Python was installed but could not be found. Close this window and run the installer again." }
}
Say "Using $Python"

# ---- 2. Program files ----------------------------------------------------------------------
$Source = $null
if ($PSScriptRoot) {
    $root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
    if (Test-Path (Join-Path $root "bridge\__main__.py")) { $Source = $root }
}
if (-not $Source) {
    Say "Downloading the program"
    $tmp = Join-Path $env:TEMP ("lmb-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $tmp | Out-Null
    $zip = Join-Path $tmp "src.zip"
    Invoke-WebRequest -Uri $SourceZip -OutFile $zip -UseBasicParsing
    Expand-Archive -Path $zip -DestinationPath $tmp
    $Source = (Get-ChildItem -Path $tmp -Directory | Where-Object { Test-Path (Join-Path $_.FullName "bridge\__main__.py") } | Select-Object -First 1).FullName
    if (-not $Source) { Fail "The download does not contain the program." }
}

Say "Stopping a running copy, if any"
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine -like "*-m bridge*" -and $_.ExecutablePath -like "$InstallDir*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 1

Say "Copying the program to $InstallDir"
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
if ((Resolve-Path $Source).Path -ne (Resolve-Path $InstallDir).Path) {
    if (Test-Path (Join-Path $InstallDir "bridge")) { Remove-Item -Recurse -Force (Join-Path $InstallDir "bridge") }
    Copy-Item -Recurse -Force (Join-Path $Source "bridge") $InstallDir
    foreach ($f in @("requirements.txt", "README.md", "LICENSE")) {
        if (Test-Path (Join-Path $Source $f)) { Copy-Item -Force (Join-Path $Source $f) $InstallDir }
    }
    New-Item -ItemType Directory -Force -Path (Join-Path $InstallDir "scripts") | Out-Null
    Copy-Item -Recurse -Force (Join-Path $Source "scripts\windows") (Join-Path $InstallDir "scripts")
}

# ---- 3. Virtual environment ------------------------------------------------------------------
$Venv = Join-Path $InstallDir ".venv"
$VenvPython = Join-Path $Venv "Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    Say "Creating the Python environment"
    & $Python -m venv $Venv
    if ($LASTEXITCODE -ne 0) { Fail "Could not create the Python environment." }
}
Say "Installing dependencies (this can take a few minutes the first time)"
& $VenvPython -m pip install --disable-pip-version-check -q --upgrade pip | Out-Host
& $VenvPython -m pip install --disable-pip-version-check -q -r (Join-Path $InstallDir "requirements.txt") | Out-Host
if ($LASTEXITCODE -ne 0) { Fail "Installing dependencies failed. Check your internet connection and run the installer again." }

# ---- 4. Start now and at every logon -----------------------------------------------------------
Say "Setting up automatic start at logon"
$Pythonw = Join-Path $Venv "Scripts\pythonw.exe"
$action = New-ScheduledTaskAction -Execute $Pythonw -Argument "-m bridge --no-browser" -WorkingDirectory $InstallDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew -StartWhenAvailable
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description "LINE <-> Muse bridge" -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName

# ---- 5. Shortcut and setup page ---------------------------------------------------------------------
$desktop = [Environment]::GetFolderPath("Desktop")
Set-Content -Path (Join-Path $desktop "LINE-Muse Setup.url") -Value "[InternetShortcut]`r`nURL=$SetupUrl`r`n" -Encoding ASCII

Say "Waiting for the bridge to start"
$up = $false
for ($i = 0; $i -lt 30; $i++) {
    try { Invoke-RestMethod -Uri ($SetupUrl + "api/state") -TimeoutSec 2 | Out-Null; $up = $true; break } catch { Start-Sleep -Seconds 1 }
}
if (-not $up) {
    Fail "The bridge did not start. See $InstallDir\data\bridge.log"
}
Start-Process $SetupUrl

Write-Host ""
Write-Host "Done. The setup page is open in your browser:" -ForegroundColor Green
Write-Host "  $SetupUrl"
Write-Host "A shortcut 'LINE-Muse Setup' is on your desktop."
Write-Host "Keep this computer on and not sleeping (Settings > System > Power > Sleep: Never)."
