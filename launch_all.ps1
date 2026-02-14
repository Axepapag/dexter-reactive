param(
    [int]$ApiPort = 8000,
    [int]$CdpPort = 9222,
    [int]$ApiTimeoutSec = 30,
    [switch]$Https,
    [switch]$NoKill
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$dexterScript = Join-Path $repoRoot "dexter.py"
$traceTerminalScript = Join-Path $repoRoot "scripts\\trace_terminal.py"
$forgeTerminalScript = Join-Path $repoRoot "scripts\\forge_terminal.py"
$dexterTerminalScript = Join-Path $repoRoot "scripts\\dexter_terminal.py"
$configPath = Join-Path $repoRoot "config.json"
$sslDir = Join-Path $repoRoot ".ssl"
$sslKey = Join-Path $sslDir "key.pem"
$sslCert = Join-Path $sslDir "cert.pem"

if (Test-Path $configPath) {
    try {
        $config = Get-Content -Raw -Path $configPath | ConvertFrom-Json
        $hasRuntimeLayers = $false
        if ($null -ne $config -and $null -ne $config.PSObject) {
            $hasRuntimeLayers = @($config.PSObject.Properties.Name) -contains "runtime_layers"
        }
        if ($hasRuntimeLayers -and $config.runtime_layers) {
            Write-Host "[launcher] Active layers: $($config.runtime_layers -join ", ")"
        }
        else {
            Write-Host "[launcher] config.json loaded (runtime_layers not set)."
        }
    }
    catch {
        Write-Host "[launcher] Warning: failed to parse config.json ($($_.Exception.Message)). Continuing..."
    }
}
else {
    # config.json is optional; defaults are used when absent.
}

function Get-ListeningPids {
    param([int]$Port)

    $pids = @()
    try {
        $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop
        $pids = $conns | Select-Object -ExpandProperty OwningProcess -Unique
    }
    catch {
        $netstatLines = netstat -ano -p tcp | Select-String -Pattern (":$Port\\s+.*LISTENING\\s+(\\d+)$")
        foreach ($line in $netstatLines) {
            $m = [regex]::Match($line.Line, "LISTENING\\s+(\\d+)$")
            if ($m.Success) {
                $pids += [int]$m.Groups[1].Value
            }
        }
        $pids = $pids | Select-Object -Unique
    }
    return @($pids | Where-Object { $_ -gt 0 })
}

function Stop-PortOwners {
    param([int]$Port)

    $pids = Get-ListeningPids -Port $Port
    if (@($pids).Length -eq 0) {
        Write-Host "[launcher] Port $Port is already free."
        return
    }

    foreach ($procId in $pids) {
        try {
            $proc = Get-Process -Id $procId -ErrorAction Stop
            Write-Host "[launcher] Stopping PID $procId ($($proc.ProcessName)) on port $Port..."
            Stop-Process -Id $procId -Force -ErrorAction Stop
        }
        catch {
            Write-Host "[launcher] Failed to stop PID $procId on port ${Port}: $($_.Exception.Message)"
        }
    }

    Start-Sleep -Milliseconds 400
    $remaining = Get-ListeningPids -Port $Port
    if (@($remaining).Length -gt 0) {
        throw "Port $Port is still occupied by PID(s): $($remaining -join ', ')"
    }
    Write-Host "[launcher] Port $Port cleared."
}

function Ensure-DevHttpsCert {
    param([string]$CertPath, [string]$KeyPath)

    if ((Test-Path $CertPath) -and (Test-Path $KeyPath)) {
        Write-Host "[launcher] HTTPS cert/key already present."
        return
    }

    $dir = Split-Path -Parent $CertPath
    if (-not (Test-Path $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }

    Write-Host "[launcher] Generating local HTTPS dev certificate..."
    $cert = New-SelfSignedCertificate `
        -DnsName @("localhost", "127.0.0.1") `
        -CertStoreLocation "Cert:\\CurrentUser\\My" `
        -FriendlyName "Dexter Reactive Dev HTTPS" `
        -KeyAlgorithm RSA `
        -KeyLength 2048 `
        -KeyExportPolicy Exportable `
        -HashAlgorithm SHA256 `
        -NotAfter (Get-Date).AddYears(3)

    if (-not $cert) {
        throw "failed to create self-signed certificate"
    }

    $toPem = {
        param([byte[]]$Bytes, [string]$Label)
        $b64 = [System.Convert]::ToBase64String($Bytes)
        $wrapped = ($b64 -split "(.{1,64})" | Where-Object { $_ -and $_.Length -gt 0 }) -join "`n"
        return "-----BEGIN $Label-----`n$wrapped`n-----END $Label-----`n"
    }

    $certPem = $null
    try {
        $certPem = $cert.ExportCertificatePem()
    } catch {
        $certDer = $cert.Export([System.Security.Cryptography.X509Certificates.X509ContentType]::Cert)
        $certPem = & $toPem $certDer "CERTIFICATE"
    }
    if (-not $certPem) { throw "failed to export certificate PEM" }
    [System.IO.File]::WriteAllText($CertPath, $certPem, [System.Text.Encoding]::ASCII)

    $rsa = [System.Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPrivateKey($cert)
    if (-not $rsa) { throw "failed to acquire private key" }
    $keyPem = $null
    try {
        $keyPem = $rsa.ExportPkcs8PrivateKeyPem()
    } catch {
        $keyBytes = $rsa.ExportPkcs8PrivateKey()
        $keyPem = & $toPem $keyBytes "PRIVATE KEY"
    }
    if (-not $keyPem) { throw "failed to export private key PEM" }
    [System.IO.File]::WriteAllText($KeyPath, $keyPem, [System.Text.Encoding]::ASCII)

    Write-Host "[launcher] Wrote cert: $CertPath"
    Write-Host "[launcher] Wrote key : $KeyPath"
}

function Wait-ApiHealthy {
    param([int]$Port, [int]$TimeoutSec, [bool]$UseHttps = $false)

    $scheme = if ($UseHttps) { "https" } else { "http" }
    $url = "${scheme}://127.0.0.1:$Port/health"
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            if ($UseHttps) {
                $resp = Invoke-WebRequest -UseBasicParsing -Uri $url -TimeoutSec 2 -SkipCertificateCheck
            } else {
                $resp = Invoke-WebRequest -UseBasicParsing -Uri $url -TimeoutSec 2
            }
            if ($resp.StatusCode -eq 200) {
                return $true
            }
        }
        catch {
            Start-Sleep -Milliseconds 350
        }
    }
    return $false
}

function Start-ToolTerminal {
    param(
        [string]$Title,
        [string]$Command
    )

    $shell = $null
    try {
        $shell = (Get-Command pwsh -ErrorAction Stop).Source
    }
    catch {
        try {
            $shell = (Get-Command powershell -ErrorAction Stop).Source
        }
        catch {
            $shell = $null
        }
    }
    if (-not $shell) {
        Write-Host "[launcher] Warning: no PowerShell executable found for terminal '$Title'."
        return
    }

    $repoEsc = $repoRoot -replace "'", "''"
    $titleEsc = $Title -replace "'", "''"
    $inline = "`$Host.UI.RawUI.WindowTitle = '$titleEsc'; Set-Location -LiteralPath '$repoEsc'; $Command"
    Start-Process -FilePath $shell -ArgumentList @("-NoExit", "-ExecutionPolicy", "Bypass", "-Command", $inline) | Out-Null
}

if (-not (Test-Path $dexterScript)) {
    throw "Missing Dexter entrypoint: $dexterScript"
}

if (-not $NoKill) {
    Stop-PortOwners -Port $ApiPort
    Stop-PortOwners -Port $CdpPort
}

if ($Https) {
    Ensure-DevHttpsCert -CertPath $sslCert -KeyPath $sslKey
}

Write-Host "[launcher] Starting API on port $ApiPort..."
$prevSslKey = $null
$prevSslCert = $null
if ($Https) {
    $prevSslKey = $env:SSL_KEY_PATH
    $prevSslCert = $env:SSL_CERT_PATH
    $env:SSL_KEY_PATH = $sslKey
    $env:SSL_CERT_PATH = $sslCert
}
try {
    $apiProc = Start-Process -FilePath "python" -ArgumentList @($dexterScript, "api", "--host", "0.0.0.0", "--port", "$ApiPort") -WorkingDirectory $repoRoot -PassThru
}
finally {
    if ($Https) {
        if ($null -eq $prevSslKey) {
            Remove-Item Env:SSL_KEY_PATH -ErrorAction SilentlyContinue
        }
        else {
            $env:SSL_KEY_PATH = $prevSslKey
        }
        if ($null -eq $prevSslCert) {
            Remove-Item Env:SSL_CERT_PATH -ErrorAction SilentlyContinue
        }
        else {
            $env:SSL_CERT_PATH = $prevSslCert
        }
    }
}
Write-Host "[launcher] API PID: $($apiProc.Id)"

$useHttps = [bool]$Https
if (-not (Wait-ApiHealthy -Port $ApiPort -TimeoutSec $ApiTimeoutSec -UseHttps:$useHttps)) {
    $healthUrl = if ($Https) { "https://127.0.0.1:$ApiPort/health" } else { "http://127.0.0.1:$ApiPort/health" }
    throw "API health check failed on $healthUrl"
}
Write-Host "[launcher] API is healthy."

if ((Test-Path $traceTerminalScript) -and (Test-Path $forgeTerminalScript) -and (Test-Path $dexterTerminalScript)) {
    $traceScriptEsc = $traceTerminalScript -replace "'", "''"
    $forgeScriptEsc = $forgeTerminalScript -replace "'", "''"
    $dexterScriptEsc = $dexterTerminalScript -replace "'", "''"
    $apiScheme = if ($Https) { "https" } else { "http" }
    $apiBaseUrl = "${apiScheme}://127.0.0.1:$ApiPort"

    Write-Host "[launcher] Opening event bus terminal..."
    Start-ToolTerminal -Title "Dexter Event Bus" -Command "python '$traceScriptEsc' --channel all --format raw --bootstrap-lines 40"

    Write-Host "[launcher] Opening memory trace terminal..."
    Start-ToolTerminal -Title "Dexter Memory Trace" -Command "python '$traceScriptEsc' --channel memory --format raw --bootstrap-lines 40"

    Write-Host "[launcher] Opening subconscious trace terminal..."
    Start-ToolTerminal -Title "Dexter Subconscious Trace" -Command "python '$traceScriptEsc' --channel subconscious --format raw --bootstrap-lines 40"

    Write-Host "[launcher] Opening Forge terminal..."
    $forgeCommand = "python '$forgeScriptEsc' --api-url '$apiBaseUrl' --format raw"
    if ($Https) {
        $forgeCommand += " --insecure"
    }
    Start-ToolTerminal -Title "Dexter Forge Terminal" -Command $forgeCommand

    Write-Host "[launcher] Opening Dexter interface terminal..."
    $dexterCommand = "python '$dexterScriptEsc' --api-url '$apiBaseUrl'"
    if ($Https) {
        $dexterCommand += " --insecure"
    }
    Start-ToolTerminal -Title "Dexter Interface" -Command $dexterCommand
}
else {
    Write-Host "[launcher] Warning: terminal scripts missing; skipping extra terminals."
}

Write-Host "[launcher] Browser UI launch disabled (dexter-browser removed)."

Write-Host ""
Write-Host "[launcher] Launch complete."
$apiHealthUrl = if ($Https) { "https://127.0.0.1:$ApiPort/health" } else { "http://127.0.0.1:$ApiPort/health" }
Write-Host "[launcher] API: $apiHealthUrl"
Write-Host "[launcher] CDP: http://127.0.0.1:$CdpPort/json/version"
Write-Host "[launcher] To skip port kills: .\\launch_all.ps1 -NoKill"
Write-Host "[launcher] To enable HTTPS dev cert: .\\launch_all.ps1 -Https"
