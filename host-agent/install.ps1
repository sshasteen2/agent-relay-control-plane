# Install relay-host from an extracted release package (Windows).
#
#   Expand-Archive relay-host-*-windows-amd64.zip
#   cd relay-host-*-windows-amd64
#   powershell -ExecutionPolicy Bypass -File .\install.ps1
#
# User-local on purpose: no admin required. Installs to
# %LOCALAPPDATA%\Programs\relay-host, a config skeleton at
# %APPDATA%\relay-host\, and a Scheduled Task that starts the agent at
# logon. A real Windows service (svc harness) is a later PR; a logon
# task is the boring 80% and needs no elevation.

$ErrorActionPreference = "Stop"

$pkg     = $PSScriptRoot
$binDir  = Join-Path $env:LOCALAPPDATA "Programs\relay-host"
$confDir = Join-Path $env:APPDATA "relay-host"
$exe     = Join-Path $binDir "relay-host.exe"
$json    = Join-Path $confDir "host-agent.json"
$secret  = Join-Path $confDir "secret"

New-Item -ItemType Directory -Force -Path $binDir, $confDir | Out-Null
Copy-Item (Join-Path $pkg "relay-host.exe") $exe -Force
Copy-Item (Join-Path $pkg "host-agent.example.json") $confDir -Force -ErrorAction SilentlyContinue

if (-not (Test-Path $json)) {
    $hub = Read-Host "Hub address (from the invite banner, e.g. 192.168.1.10:8765)"
    if ($hub -notmatch '^https?://') { $hub = "http://$hub" }
    $name = Read-Host "Name this host for the hub (e.g. $env:COMPUTERNAME)"
    if (-not $name) { $name = $env:COMPUTERNAME }
    @"
{
  "hub_url": "$hub",
  "name": "$name",
  "herdr_enabled": false
}
"@ | Set-Content -Encoding UTF8 $json
    Write-Host "wrote $json - hub_url $hub (RELAY_HUB_URL overrides it)."
} else {
    Write-Host "kept existing $json"
}

if (-not (Test-Path $secret)) {
    "paste-the-host-invite-secret-here" | Set-Content -Encoding UTF8 $secret
    Write-Host "wrote $secret - replace the placeholder with the secret from"
    Write-Host "'relay invite <name> --host' on the hub machine (treat it like a password)."
} else {
    Write-Host "kept existing $secret"
}

schtasks /Create /F /TN "relay-host" /SC onlogon /RL LIMITED `
    /TR "`"$exe`" -config `"$json`"" | Out-Null
Write-Host ""
Write-Host "Installed and registered a logon task. Start it now with:"
Write-Host "  schtasks /Run /TN `"relay-host`""
Write-Host "Check in with:"
Write-Host "  schtasks /Query /TN `"relay-host`" /V"
Write-Host "Remove it with:"
Write-Host "  schtasks /Delete /TN `"relay-host`" /F"
