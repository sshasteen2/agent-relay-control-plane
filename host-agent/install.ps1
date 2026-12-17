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
    # An empty answer must never write hub_url "http://" — a config
    # that can never connect. Re-prompt up to three times, then fail
    # loudly instead of silently installing something broken.
    $hub = ""
    for ($i = 0; $i -lt 3; $i++) {
        $hub = Read-Host "Hub address (from the invite banner, e.g. 192.168.1.10:8765)"
        if ($hub) { break }
    }
    if (-not $hub) {
        Write-Error "a hub address is required - run install.ps1 in a PowerShell window and answer the prompt."
        exit 1
    }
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
# runs on battery. Apostrophes in profile paths (O'Brien) would break
# the single-quoted sections, so they are doubled per PowerShell rules.
$exeQ = $exe.Replace("'", "''")
$jsonQ = $json.Replace("'", "''")
$inner = "& '$exeQ' -config '$jsonQ'"
$action    = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -Command `"$inner`""
# Scope the trigger to this user: an unscoped -AtLogOn fires at every
# account's logon while running as this principal.
$trigger   = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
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
Write-Host "Installed and registered a logon task. Do NOT start it yet - the"
Write-Host "secret above is still a placeholder. Paste the real secret, then"
Write-Host "start it with:"
Write-Host "  schtasks /Run /TN `"relay-host`""
Write-Host "Check in with:"
Write-Host "  schtasks /Query /TN `"relay-host`" /V"
Write-Host "Remove it with:"
Write-Host "  schtasks /Delete /TN `"relay-host`" /F"
