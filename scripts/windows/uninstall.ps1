# Removes the LINE <-> Muse bridge.  Add -Purge to also delete your settings (data folder).
#   powershell -ExecutionPolicy Bypass -File "%LOCALAPPDATA%\LineMuseBridge\scripts\windows\uninstall.ps1"
param([switch]$Purge)

$TaskName   = "LineMuseBridge"
$InstallDir = Join-Path $env:LOCALAPPDATA "LineMuseBridge"

Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue

# The bridge and anything it started from its folder (cloudflared, caddy, muse-cli).
Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object { $_.ExecutablePath -and $_.ExecutablePath -like "$InstallDir*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 1

Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path ([Environment]::GetFolderPath("Desktop")) "LINE-Muse Setup.url")

if (Test-Path $InstallDir) {
    Get-ChildItem $InstallDir | Where-Object { $Purge -or $_.Name -ne "data" } |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    if ($Purge) { Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $InstallDir }
}

Write-Host "Removed the LINE <-> Muse bridge." -ForegroundColor Green
if (-not $Purge) { Write-Host "Your settings are kept in $InstallDir\data (run with -Purge to delete them)." }
Write-Host "Your Muse login used by muse-cli is in $env:USERPROFILE\.config\muse-cli (delete it if you no longer need it)."
