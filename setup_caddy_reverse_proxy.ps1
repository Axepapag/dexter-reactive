param(
    [string]$Domain = "api.gliksbot.com",
    [string]$Upstream = "127.0.0.1:8000",
    [string]$InstallDir = "C:\Caddy",
    [string]$Email = "",
    [switch]$SkipFirewall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Test-IsAdmin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $p = New-Object Security.Principal.WindowsPrincipal($id)
    return $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Ensure-Dir([string]$Path) {
    if (-not (Test-Path $Path)) {
        New-Item -ItemType Directory -Force -Path $Path | Out-Null
    }
}

function Download-Caddy([string]$DestinationExe) {
    $tmpZip = Join-Path $env:TEMP "caddy_windows_amd64.zip"
    $url = "https://caddyserver.com/api/download?os=windows&arch=amd64&p=github.com/caddy-dns/cloudflare"
    Write-Host "[setup] Downloading Caddy..."
    Invoke-WebRequest -Uri $url -OutFile $tmpZip
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::ExtractToDirectory($tmpZip, (Split-Path $DestinationExe -Parent), $true)
    Remove-Item $tmpZip -Force -ErrorAction SilentlyContinue
    if (-not (Test-Path $DestinationExe)) {
        throw "caddy.exe not found after download."
    }
}

function Write-Caddyfile([string]$Path, [string]$Host, [string]$Backend, [string]$TlsEmail) {
    $tlsBlock = ""
    if ($TlsEmail.Trim()) {
        $tlsBlock = "    tls $TlsEmail`n"
    }

    $content = @"
{
    auto_https on
}

$Host {
$tlsBlock    encode gzip
    reverse_proxy $Backend
}
"@
    Set-Content -Path $Path -Value $content -Encoding UTF8
}

if (-not (Test-IsAdmin)) {
    throw "Run this script as Administrator."
}

$repoRoot = Split-Path -Parent $PSScriptRoot
Ensure-Dir $InstallDir

$caddyExe = Join-Path $InstallDir "caddy.exe"
$caddyfile = Join-Path $InstallDir "Caddyfile"

if (-not (Test-Path $caddyExe)) {
    Download-Caddy -DestinationExe $caddyExe
} else {
    Write-Host "[setup] Found existing Caddy at $caddyExe"
}

Write-Caddyfile -Path $caddyfile -Host $Domain -Backend $Upstream -TlsEmail $Email
Write-Host "[setup] Wrote Caddyfile: $caddyfile"

if (-not $SkipFirewall) {
    Write-Host "[setup] Configuring firewall rules for 80/443..."
    if (-not (Get-NetFirewallRule -DisplayName "Dexter Caddy HTTP 80" -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName "Dexter Caddy HTTP 80" -Direction Inbound -Action Allow -Protocol TCP -LocalPort 80 | Out-Null
    }
    if (-not (Get-NetFirewallRule -DisplayName "Dexter Caddy HTTPS 443" -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName "Dexter Caddy HTTPS 443" -Direction Inbound -Action Allow -Protocol TCP -LocalPort 443 | Out-Null
    }
}

Write-Host "[setup] Installing or updating Caddy Windows service..."
Push-Location $InstallDir
try {
    & $caddyExe stop | Out-Null
} catch {}

try {
    & $caddyExe service uninstall | Out-Null
} catch {}

& $caddyExe service install --config $caddyfile --adapter caddyfile
& $caddyExe start
Pop-Location

Write-Host ""
Write-Host "[setup] Done."
Write-Host "[setup] Domain    : https://$Domain"
Write-Host "[setup] Upstream  : http://$Upstream"
Write-Host "[setup] Caddyfile : $caddyfile"
Write-Host ""
Write-Host "[setup] Next checks:"
Write-Host "  1) DNS A record for $Domain points to this server public IP"
Write-Host "  2) API is running locally on $Upstream"
Write-Host "  3) Test: https://$Domain/health"
