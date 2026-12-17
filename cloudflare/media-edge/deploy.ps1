# Deploys the reporter file Worker (media.vartamaanai.com) with its R2 bucket and D1 database. Run it in PowerShell from
# this folder:  .\deploy.ps1   It never prints a secret, stops at the first step that fails and is safe to run again.
# Secrets: OFFICE_KEY (made here once, kept in testing\local-dev\media.env as MEDIA_EDGE_KEY); SUPABASE_URL and
# SUPABASE_KEY, the portal's public Supabase address and publishable key, read from the portal's .env.local.
# Not "Stop": Windows PowerShell 5.1 turns any line a program writes to stderr (wrangler prints notices there) into an
# error. Each step is checked by its exit code instead (Assert-Ok), and every web check below uses -ErrorAction Stop.
$ErrorActionPreference = "Continue"
Set-Location $PSScriptRoot
$mediaFile  = "C:\vartmaan\code\testing\local-dev\media.env"
$portalEnv  = "C:\vartmaan\code\samvadia\reporterportal\.env.local"
$hostName   = "media.vartamaanai.com"
$bucket     = "samvadia-reporter-media"
$database   = "samvadia-media"
$origin     = "https://finreporter.vartamaanai.com"

function Assert-Ok($what) {
    if ($LASTEXITCODE -ne 0) { throw "Stopped: $what failed (exit code $LASTEXITCODE). Nothing after it was done." }
}

function Get-Value($file, $name) {
    if (-not (Test-Path $file)) { return "" }
    $line = Get-Content $file | Where-Object { $_ -match "^\s*$name\s*=" } | Select-Object -Last 1
    if (-not $line) { return "" }
    return ($line -split "=", 2)[1].Trim().Trim('"').Trim("'")
}

function New-Secret([int]$bytes) {
    $b = New-Object byte[] $bytes
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
    return (-join ($b | ForEach-Object { $_.ToString("x2") }))
}

if (-not (Get-Value $mediaFile "MEDIA_EDGE_KEY")) {
    if (-not (Test-Path $mediaFile)) {
        Set-Content -Path $mediaFile -Encoding UTF8 -Value "# Reporter file Worker (samvadia\backend\cloudflare\media-edge). Never commit or share this file."
    }
    Add-Content -Path $mediaFile -Value ("`r`nMEDIA_EDGE_KEY=" + (New-Secret 32)) -Encoding UTF8
}
$officeKey   = Get-Value $mediaFile "MEDIA_EDGE_KEY"
$supabaseUrl = Get-Value $portalEnv "NEXT_PUBLIC_SUPABASE_URL"
$supabaseKey = Get-Value $portalEnv "NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY"
if (-not $supabaseUrl -or -not $supabaseKey) {
    Write-Error -ErrorAction Stop "NEXT_PUBLIC_SUPABASE_URL / NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY are missing in $portalEnv."
}
if (-not $supabaseUrl.StartsWith("https://")) { Write-Error -ErrorAction Stop "The portal's Supabase URL must start with https://." }

if (-not (Test-Path node_modules)) { npm install; Assert-Ok "npm install" }
node --test test/worker.test.mjs | Out-Null; Assert-Ok "the Worker tests"

# whoami can exit 0 while logged out, so read what it says.
$who = npx wrangler whoami 2>&1 | Out-String
if ($LASTEXITCODE -ne 0 -or $who -match "not authenticated|You are not logged in") {
    Write-Host "Opening the Cloudflare login in your browser: log in and click Allow."
    npx wrangler login; Assert-Ok "wrangler login"
}

$buckets = npx wrangler r2 bucket list 2>&1 | Out-String
Assert-Ok "listing the R2 buckets"
if ($buckets -notmatch "(?m)^name:\s+$bucket\s*$") {
    npx wrangler r2 bucket create $bucket; Assert-Ok "creating the R2 bucket $bucket"
}
# R2's own clean-up, behind the Worker's: unfinished uploads dropped after 1 day, any file deleted after 10 days.
$rules = npx wrangler r2 bucket lifecycle list $bucket 2>&1 | Out-String
Assert-Ok "listing the bucket's lifecycle rules"
if ($rules -notmatch "samvadia-cleanup") {
    npx wrangler r2 bucket lifecycle add $bucket samvadia-cleanup "sub/" --abort-multipart-days 1 --expire-days 10 --force
    Assert-Ok "adding the bucket's clean-up rule"
}

$toml = Get-Content wrangler.toml -Raw
if ($toml -match "REPLACE_WITH_ID_FROM_d1_create") {
    $out = npx wrangler d1 create $database 2>&1 | Out-String
    Assert-Ok "creating the D1 database"
    if ($out -notmatch '"?database_id"?\s*[=:]\s*"([0-9a-f-]{36})"') {
        throw "Could not read the database id. Run: npx wrangler d1 list  and paste the id of $database into wrangler.toml"
    }
    [IO.File]::WriteAllText((Join-Path $PSScriptRoot "wrangler.toml"), ($toml -replace "REPLACE_WITH_ID_FROM_d1_create", $Matches[1]))
}
npx wrangler d1 execute $database --remote --file schema.sql --yes
Assert-Ok "creating the uploads tables"

npx wrangler deploy
Assert-Ok "wrangler deploy"

# Secrets go in one bulk call from a temporary file: exact bytes (UTF-8, no BOM), deleted straight after.
$tmp = Join-Path $env:TEMP ("media-edge-" + [guid]::NewGuid().ToString("N") + ".json")
try {
    $json = (@{ OFFICE_KEY = $officeKey; SUPABASE_URL = $supabaseUrl; SUPABASE_KEY = $supabaseKey } | ConvertTo-Json -Compress)
    [IO.File]::WriteAllText($tmp, $json, (New-Object System.Text.UTF8Encoding($false)))
    npx wrangler secret bulk $tmp
    Assert-Ok "setting the secrets"
} finally {
    Remove-Item $tmp -Force -ErrorAction SilentlyContinue
}

# Check it really works (a new custom domain can take a few minutes to answer).
Write-Host "Checking https://$hostName ..."
$ok = $false
for ($i = 0; $i -lt 18 -and -not $ok; $i++) {
    try {
        $h = Invoke-WebRequest -UseBasicParsing "https://$hostName/health" -TimeoutSec 10 -ErrorAction Stop
        $ok = ($h.Content -eq "ok")
    } catch { Start-Sleep -Seconds 10 }
}
if (-not $ok) { throw "https://$hostName/health does not answer yet. Wait a few minutes and run the script again." }

$s = Invoke-WebRequest -UseBasicParsing "https://$hostName/office/stats" -Headers @{ Authorization = "Bearer $officeKey" } -TimeoutSec 10 -ErrorAction Stop
if ($s.StatusCode -ne 200) { throw "The office key check failed: OFFICE_KEY does not match media.env." }

$pre = Invoke-WebRequest -UseBasicParsing "https://$hostName/uploads" -Method Options -Headers @{ Origin = $origin; "Access-Control-Request-Method" = "PUT" } -TimeoutSec 10 -ErrorAction Stop
if ($pre.Headers["Access-Control-Allow-Origin"] -ne $origin) { throw "The portal's address is not allowed (ALLOWED_ORIGINS in wrangler.toml)." }

# Windows PowerShell 5.1 throws WebException and PowerShell 7 HttpResponseException; both carry the answer's status.
$status = 0
try {
    Invoke-WebRequest -UseBasicParsing "https://$hostName/uploads" -Method Post -ContentType "application/json" -Body '{"submission_id":"00000000-0000-4000-8000-000000000000","filename":"a.jpg","size":1}' -TimeoutSec 10 -ErrorAction Stop | Out-Null
    $status = 200
} catch {
    if (-not $_.Exception.Response) { throw }
    $status = [int]$_.Exception.Response.StatusCode
}
if ($status -eq 200) { throw "An upload without a login was accepted: stop and check the Worker." }
if ($status -ne 401) { throw "An upload without a login answered $status, not 401." }

# The office collects from the Worker: its URL goes next to the key in media.env (stack.py reads both).
if (-not (Get-Value $mediaFile "MEDIA_EDGE_URL")) { Add-Content -Path $mediaFile -Value "`r`nMEDIA_EDGE_URL=https://$hostName" -Encoding UTF8 }

Write-Host ""
Write-Host "Deployed and checked: health ok, office key ok, portal address allowed, no upload without a login."
Write-Host "Bucket: $bucket   Database: $database   Address: https://$hostName"
Write-Host "The office starts collecting after the next restart of the API + worker."
