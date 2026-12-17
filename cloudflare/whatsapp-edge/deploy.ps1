# Deploys the WhatsApp Worker. Run it in PowerShell from this folder:  .\deploy.ps1
# It never prints a secret. Two things are done by hand: log in to Cloudflare in the browser when asked, and paste the
# URL and verify token into Meta. It stops at the first step that fails and is safe to run again.
# Secrets come from whatsapp.env: WHATSAPP_APP_SECRET (Meta app), WHATSAPP_EDGE_VERIFY_TOKEN, WHATSAPP_EDGE_KEY
# (the last two are made here once if missing).
# Not "Stop": Windows PowerShell 5.1 turns any line a program writes to stderr (wrangler prints notices there) into an
# error. Each step is checked by its exit code instead (Assert-Ok), and every web check below uses -ErrorAction Stop.
$ErrorActionPreference = "Continue"
Set-Location $PSScriptRoot
$waFile   = "C:\vartmaan\code\testing\local-dev\whatsapp.env"
$hostName = "wa.vartamaanai.com"

function Assert-Ok($what) {
    if ($LASTEXITCODE -ne 0) { throw "Stopped: $what failed (exit code $LASTEXITCODE). Nothing after it was done." }
}

function Get-Value($name) {
    $line = Get-Content $waFile | Where-Object { $_ -match "^\s*$name\s*=" } | Select-Object -Last 1
    if (-not $line) { return "" }
    return ($line -split "=", 2)[1].Trim().Trim('"').Trim("'")
}

function New-Secret([int]$bytes) {
    $b = New-Object byte[] $bytes
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
    return (-join ($b | ForEach-Object { $_.ToString("x2") }))
}

# Make the verify token and the office key once (kept in whatsapp.env, never printed).
foreach ($pair in @(@("WHATSAPP_EDGE_VERIFY_TOKEN", 12, "wa-"), @("WHATSAPP_EDGE_KEY", 32, ""))) {
    if (-not (Get-Value $pair[0])) {
        Add-Content -Path $waFile -Value ("`r`n" + $pair[0] + "=" + $pair[2] + (New-Secret $pair[1])) -Encoding UTF8
    }
}
$appSecret   = Get-Value "WHATSAPP_APP_SECRET"
$verifyToken = Get-Value "WHATSAPP_EDGE_VERIFY_TOKEN"
$pullKey     = Get-Value "WHATSAPP_EDGE_KEY"
if (-not $appSecret) { Write-Error -ErrorAction Stop "WHATSAPP_APP_SECRET is empty in $waFile (Meta app > App settings > Basic > App secret)." }

if (-not (Test-Path node_modules)) { npm install; Assert-Ok "npm install" }
node --test test/worker.test.mjs | Out-Null; Assert-Ok "the Worker tests"

# whoami can exit 0 while logged out, so read what it says.
$who = npx wrangler whoami 2>&1 | Out-String
if ($LASTEXITCODE -ne 0 -or $who -match "not authenticated|You are not logged in") {
    Write-Host "Opening the Cloudflare login in your browser: log in and click Allow."
    npx wrangler login; Assert-Ok "wrangler login"
}

$toml = Get-Content wrangler.toml -Raw
if ($toml -match "REPLACE_WITH_ID_FROM_d1_create") {
    $out = npx wrangler d1 create samvadia-whatsapp 2>&1 | Out-String
    Assert-Ok "creating the D1 database"
    if ($out -notmatch '"?database_id"?\s*[=:]\s*"([0-9a-f-]{36})"') {
        throw "Could not read the database id. Run: npx wrangler d1 list  and paste the id of samvadia-whatsapp into wrangler.toml"
    }
    [IO.File]::WriteAllText((Join-Path $PSScriptRoot "wrangler.toml"), ($toml -replace "REPLACE_WITH_ID_FROM_d1_create", $Matches[1]))
}
npx wrangler d1 execute samvadia-whatsapp --remote --file schema.sql --yes
Assert-Ok "creating the deliveries table"

npx wrangler deploy
Assert-Ok "wrangler deploy"

# Secrets go in one bulk call from a temporary file: exact bytes (UTF-8, no BOM, no line ending), deleted straight after.
$tmp = Join-Path $env:TEMP ("wa-edge-" + [guid]::NewGuid().ToString("N") + ".json")
try {
    $json = (@{ APP_SECRET = $appSecret; VERIFY_TOKEN = $verifyToken; PULL_KEY = $pullKey } | ConvertTo-Json -Compress)
    [IO.File]::WriteAllText($tmp, $json, (New-Object System.Text.UTF8Encoding($false)))
    npx wrangler secret bulk $tmp
    Assert-Ok "setting the secrets"
} finally {
    Remove-Item $tmp -Force -ErrorAction SilentlyContinue
}

# Check it really works before Meta is pointed at it (a new custom domain can take a few minutes to answer).
Write-Host "Checking https://$hostName ..."
$ok = $false
for ($i = 0; $i -lt 18 -and -not $ok; $i++) {
    try {
        $h = Invoke-WebRequest -UseBasicParsing "https://$hostName/health" -TimeoutSec 10 -ErrorAction Stop
        $ok = ($h.Content -eq "ok")
    } catch { Start-Sleep -Seconds 10 }
}
if (-not $ok) { throw "https://$hostName/health does not answer yet. Wait a few minutes and run the script again." }

$challenge = [string](Get-Random)
$v = Invoke-WebRequest -UseBasicParsing "https://$hostName/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=$([uri]::EscapeDataString($verifyToken))&hub.challenge=$challenge" -TimeoutSec 10 -ErrorAction Stop
if ($v.Content -ne $challenge) { throw "The verify token check failed: the VERIFY_TOKEN secret does not match whatsapp.env." }

$s = Invoke-WebRequest -UseBasicParsing "https://$hostName/stats" -Headers @{ Authorization = "Bearer $pullKey" } -TimeoutSec 10 -ErrorAction Stop
if ($s.StatusCode -ne 200) { throw "The office key check failed: the PULL_KEY secret does not match whatsapp.env." }

# The office collects from the Worker: its URL goes next to the key in whatsapp.env (stack.py reads both).
if (-not (Get-Value "WHATSAPP_EDGE_URL")) { Add-Content -Path $waFile -Value "`r`nWHATSAPP_EDGE_URL=https://$hostName" -Encoding UTF8 }

Write-Host ""
Write-Host "Deployed and checked: health ok, verify token ok, office key ok."
Write-Host "In Meta: callback URL  https://$hostName/webhooks/whatsapp"
Write-Host "         verify token  = WHATSAPP_EDGE_VERIFY_TOKEN in $waFile (open it in the editor)"
Write-Host "The office starts collecting after the next restart of the API + worker."
