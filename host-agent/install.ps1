# Install relay-host from an extracted release package (Windows).
#
#   Expand-Archive relay-host-*-windows-amd64.zip
#   cd relay-host-*-windows-amd64
#   powershell -ExecutionPolicy Bypass -File .\install.ps1
#
# User-local on purpose: no admin required. Installs to
# %LOCALAPPDATA%\Programs\relay-host, a config skeleton at
# %APPDATA%\relay-host\, and a Scheduled Task that starts the agent
# hidden at logon (no execution-time limit, runs on battery). A real
# Windows service (svc harness) is a later PR; a logon task is the
# boring 80% and needs no elevation.

$ErrorActionPreference = "Stop"

$pkg     = $PSScriptRoot
$binDir  = Join-Path $env:LOCALAPPDATA "Programs\relay-host"
$confDir = Join-Path $env:APPDATA "relay-host"
$exe     = Join-Path $binDir "relay-host.exe"
$json    = Join-Path $confDir "host-agent.json"
$secret  = Join-Path $confDir "secret"

# Windows PowerShell 5.1's Set-Content -Encoding UTF8 writes a BOM,
# which Go's JSON parser rejects and TrimSpace won't strip. Write
# BOM-free UTF-8 everywhere.
$utf8NoBom = New-Object System.Text.UTF8Encoding $false

New-Item -ItemType Directory -Force -Path $binDir, $confDir | Out-Null
Copy-Item (Join-Path $pkg "relay-host.exe") $exe -Force
Copy-Item (Join-Path $pkg "host-agent.example.json") $confDir -Force -ErrorAction SilentlyContinue

if (-not (Test-Path $json)) {
    $hub = Read-Host "Hub address (from the invite banner, e.g. 192.168.1.10:8765)"
    if ($hub -notmatch '^https?://') { $hub = "http://$hub" }
    $name = Read-Host "Name this host for the hub (e.g. $env:COMPUTERNAME)"
    if (-not $name) { $name = $env:COMPUTERNAME }
    $config = [ordered]@{
        hub_url       = $hub
        name          = $name
        secret_file   = $secret
        herdr_enabled = $false
    }
    $jsonText = ConvertTo-Json $config
    [System.IO.File]::WriteAllText($json, $jsonText, $utf8NoBom)
    Write-Host "wrote $json - hub_url $hub (RELAY_HUB_URL overrides it)."
} else {
    Write-Host "kept existing $json"
}

if (-not (Test-Path $secret)) {
    [System.IO.File]::WriteAllText($secret, "paste-the-host-invite-secret-here`r`n", $utf8NoBom)
    Write-Host "wrote $secret - replace the placeholder with the secret from"
    Write-Host "'relay invite <name> --host' on the hub machine (treat it like a password)."
} else {
    Write-Host "kept existing $secret"
}

# The agent reads the secret from the config's secret_file key, so the
# task needs no environment. Hidden window at logon, no 72-hour limit,
# runs on battery.
$action    = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -Command `"& '$exe' -config '$json'`""
$trigger   = New-ScheduledTaskTrigger -AtLogOn
$settings  = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited
try {
    Register-ScheduledTask -TaskName "relay-host" -Action $action -Trigger $trigger `
        -Settings $settings -Principal $principal -Force | Out-Null
} catch {
    Write-Error "registering the logon task failed: $_"
    exit 1
}

Write-Host ""
Write-Host "Installed and registered a logon task. Start it now with:"
schtasks /Run /TN "relay-host" | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Warning "schtasks /Run returned $LASTEXITCODE - start it from Task Scheduler manually."
}
Write-Host "Check in with:"
Write-Host "  schtasks /Query /TN `"relay-host`" /V"
Write-Host "Remove it with:"
Write-Host "  schtasks /Delete /TN `"relay-host`" /F"
