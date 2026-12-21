# One-time setup for Windows Server 2019 (no Docker / WSL2).
# Installs Python 3.12, PostgreSQL 16 (port 5433), Redis (port 6379), ffmpeg,
# creates the venv, writes .env, runs migrations, opens port 8000 and
# exposes it through Tailscale Funnel. Safe to run again: finished steps are skipped.
#
# Run via setup_server2019.bat (it asks for Administrator rights).

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"   # Invoke-WebRequest is very slow with the progress bar
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Downloads  = Join-Path $env:TEMP "tiktok-setup"
New-Item -ItemType Directory -Force $Downloads | Out-Null

# ---- Versions / download links (change here if a link stops working) ----
$PythonUrl   = "https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe"
$PostgresUrl = "https://get.enterprisedb.com/postgresql/postgresql-16.4-1-windows-x64.exe"
# Celery 5.6 / kombu 5.7 need Redis >= 6.2 (ZADD ... GT); tporadowski's Redis 5 is too old
$RedisUrl    = "https://github.com/redis-windows/redis-windows/releases/download/8.12.2/Redis-8.12.2-Windows-x64-msys2-with-Service.zip"
$RedisDir    = "C:\Redis"
$FfmpegUrl   = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"

$PgDir    = "C:\Program Files\PostgreSQL\16"
$PgPort   = 5433
$PyExe    = "C:\Program Files\Python312\python.exe"
$FfmpegDir = "C:\ffmpeg"

function Step($msg) { Write-Host ""; Write-Host "==== $msg ====" -ForegroundColor Cyan }
function Ok($msg)   { Write-Host "  OK: $msg" -ForegroundColor Green }
function Warn($msg) { Write-Host "  WARNING: $msg" -ForegroundColor Yellow }

function Get-File($url, $name) {
    $out = Join-Path $Downloads $name
    if (-not (Test-Path $out)) {
        Write-Host "  Downloading $url"
        Invoke-WebRequest -Uri $url -OutFile $out -UseBasicParsing
    }
    return $out
}

function New-Password([int]$len = 24) {
    $chars = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789".ToCharArray()
    -join (1..$len | ForEach-Object { $chars | Get-Random })
}

function Add-ToMachinePath($dir) {
    $path = [Environment]::GetEnvironmentVariable("Path", "Machine")
    if (($path -split ";") -notcontains $dir) {
        [Environment]::SetEnvironmentVariable("Path", "$path;$dir", "Machine")
    }
    if (($env:Path -split ";") -notcontains $dir) { $env:Path = "$env:Path;$dir" }
}

# ---- .env helpers (keep every existing key, only set the ones we manage) ----
$EnvFile = Join-Path $ProjectDir ".env"
function Read-EnvLines { if (Test-Path $EnvFile) { [IO.File]::ReadAllLines($EnvFile) } else { @() } }
function Get-EnvValue($key) {
    foreach ($l in Read-EnvLines) { if ($l -match "^\s*$key\s*=(.*)$") { return $Matches[1].Trim() } }
    return $null
}
function Set-EnvValue($key, $value) {
    $lines = New-Object Collections.Generic.List[string]
    foreach ($l in @(Read-EnvLines)) { $lines.Add($l) }
    $found = $false
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i] -match "^\s*$key\s*=") { $lines[$i] = "$key=$value"; $found = $true }
    }
    if (-not $found) { $lines.Add("$key=$value") }
    [IO.File]::WriteAllLines($EnvFile, $lines, (New-Object Text.UTF8Encoding $false))
}

# ---------------------------------------------------------------------------
Step "1/9 Check Administrator rights"
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { throw "Run this script as Administrator (use setup_server2019.bat)." }
Ok "Running as Administrator in $ProjectDir"

# ---------------------------------------------------------------------------
Step "2/9 Python 3.12"
if (Test-Path $PyExe) {
    Ok "Already installed: $PyExe"
} else {
    $f = Get-File $PythonUrl "python-3.12.exe"
    Start-Process $f -Wait -ArgumentList "/quiet InstallAllUsers=1 PrependPath=1 Include_test=0"
    if (-not (Test-Path $PyExe)) { throw "Python install failed." }
    Ok "Installed $PyExe"
}

# ---------------------------------------------------------------------------
Step "3/9 PostgreSQL 16 (port $PgPort)"
$DbName = Get-EnvValue "DB_NAME";     if (-not $DbName) { $DbName = "tiktok_orchestrator" }
$DbUser = Get-EnvValue "DB_USER";     if (-not $DbUser) { $DbUser = "tiktok_user" }
$DbPass = Get-EnvValue "DB_PASSWORD"
if (-not $DbPass -or $DbPass -eq "change-me") { $DbPass = New-Password }
$PgAdminFile = Join-Path $ProjectDir "postgres_admin_password.txt"
$Psql = Join-Path $PgDir "bin\psql.exe"

if (Test-Path $Psql) {
    Ok "Already installed: $PgDir"
} else {
    $PgSuperPass = New-Password
    $f = Get-File $PostgresUrl "postgresql-16.exe"
    Write-Host "  Installing PostgreSQL (a few minutes)..."
    Start-Process $f -Wait -ArgumentList @(
        "--mode", "unattended", "--unattendedmodeui", "none",
        "--superpassword", $PgSuperPass, "--serverport", "$PgPort",
        "--prefix", "`"$PgDir`"", "--datadir", "`"$PgDir\data`"",
        "--disable-components", "stackbuilder,pgAdmin")
    if (-not (Test-Path $Psql)) { throw "PostgreSQL install failed." }
    Set-Content -Path $PgAdminFile -Value "postgres superuser password: $PgSuperPass" -Encoding ASCII
    Ok "Installed. Superuser password saved to $PgAdminFile"
}

if (Test-Path $PgAdminFile) {
    $PgSuperPass = ((Get-Content $PgAdminFile) -split ": ", 2)[1].Trim()
    $env:PGPASSWORD = $PgSuperPass
    $roleExists = & $Psql -U postgres -h 127.0.0.1 -p $PgPort -tAc "SELECT 1 FROM pg_roles WHERE rolname='$DbUser'"
    if ($roleExists -ne "1") {
        & $Psql -U postgres -h 127.0.0.1 -p $PgPort -c "CREATE USER $DbUser WITH PASSWORD '$DbPass';" | Out-Null
        Ok "Created user $DbUser"
    } else {
        & $Psql -U postgres -h 127.0.0.1 -p $PgPort -c "ALTER USER $DbUser WITH PASSWORD '$DbPass';" | Out-Null
        Ok "User $DbUser exists (password synced with .env)"
    }
    $dbExists = & $Psql -U postgres -h 127.0.0.1 -p $PgPort -tAc "SELECT 1 FROM pg_database WHERE datname='$DbName'"
    if ($dbExists -ne "1") {
        & $Psql -U postgres -h 127.0.0.1 -p $PgPort -c "CREATE DATABASE $DbName OWNER $DbUser;" | Out-Null
        Ok "Created database $DbName"
    } else { Ok "Database $DbName exists" }
    Remove-Item Env:PGPASSWORD
} else {
    Warn "PostgreSQL was installed before this script; superuser password unknown."
    Warn "Create user '$DbUser' / database '$DbName' yourself and put the password in .env (DB_PASSWORD)."
}

# ---------------------------------------------------------------------------
Step "4/9 Redis (port 6379)"
$svc = Get-CimInstance Win32_Service -Filter "Name='Redis'" -ErrorAction SilentlyContinue
if ($svc -and $svc.PathName -notlike "*RedisService.exe*") {
    # Old Redis 5 (tporadowski MSI) from an earlier run of this script: remove it
    Warn "Removing old Redis service: $($svc.PathName)"
    Stop-Service -Name "Redis" -Force -ErrorAction SilentlyContinue
    $msi = Get-ChildItem "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                         "HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall" -ErrorAction SilentlyContinue |
           Get-ItemProperty | Where-Object { $_.DisplayName -like "Redis*" -and $_.PSChildName -like "{*" }
    foreach ($m in $msi) { Start-Process msiexec.exe -Wait -ArgumentList "/x $($m.PSChildName) /qn" }
    if (Get-Service -Name "Redis" -ErrorAction SilentlyContinue) { sc.exe delete Redis | Out-Null; Start-Sleep 2 }
    $svc = $null
}
if ($svc) {
    Ok "Redis service already installed"
} else {
    $f = Get-File $RedisUrl "redis8.zip"
    $tmp = Join-Path $Downloads "redis-extract"
    if (Test-Path $tmp) { Remove-Item -Recurse -Force $tmp }
    Expand-Archive -Path $f -DestinationPath $tmp
    $inner = Get-ChildItem $tmp -Directory | Select-Object -First 1
    New-Item -ItemType Directory -Force "$RedisDir\data" | Out-Null
    Copy-Item -Recurse -Force (Join-Path $inner.FullName "*") $RedisDir
    & "$RedisDir\RedisService.exe" install -c "$RedisDir\redis.conf" --dir "$RedisDir\data" --port 6379 --start-mode auto
    if (-not (Get-Service -Name "Redis" -ErrorAction SilentlyContinue)) { throw "Redis service install failed." }
    Ok "Installed Redis 8 to $RedisDir"
}
Add-ToMachinePath $RedisDir
Set-Service -Name "Redis" -StartupType Automatic
Start-Service -Name "Redis"
$ver = (& "$RedisDir\redis-cli.exe" -p 6379 INFO server | Select-String "redis_version") -replace "\s", ""
Ok "Redis service running ($ver)"

# ---------------------------------------------------------------------------
Step "5/9 ffmpeg"
if (Test-Path "$FfmpegDir\bin\ffmpeg.exe") {
    Ok "Already installed: $FfmpegDir"
} else {
    $f = Get-File $FfmpegUrl "ffmpeg.zip"
    $tmp = Join-Path $Downloads "ffmpeg-extract"
    if (Test-Path $tmp) { Remove-Item -Recurse -Force $tmp }
    Expand-Archive -Path $f -DestinationPath $tmp
    $inner = Get-ChildItem $tmp -Directory | Select-Object -First 1
    New-Item -ItemType Directory -Force $FfmpegDir | Out-Null
    Copy-Item -Recurse -Force (Join-Path $inner.FullName "*") $FfmpegDir
    Ok "Installed to $FfmpegDir"
}
Add-ToMachinePath "$FfmpegDir\bin"

# ---------------------------------------------------------------------------
Step "6/9 .env"
$TsExe = "C:\Program Files\Tailscale\tailscale.exe"
$TsHost = $null
if (Test-Path $TsExe) {
    try { $TsHost = ((& $TsExe status --json | ConvertFrom-Json).Self.DNSName).TrimEnd(".") } catch { }
}
if (-not (Get-EnvValue "SECRET_KEY") -or (Get-EnvValue "SECRET_KEY") -eq "change-me-in-production") {
    Set-EnvValue "SECRET_KEY" (New-Password 50)
}
if ($null -eq (Get-EnvValue "DEBUG")) { Set-EnvValue "DEBUG" "True" }
Set-EnvValue "DB_NAME" $DbName
Set-EnvValue "DB_USER" $DbUser
Set-EnvValue "DB_PASSWORD" $DbPass
Set-EnvValue "DB_HOST" "127.0.0.1"
Set-EnvValue "DB_PORT" "$PgPort"
Set-EnvValue "REDIS_URL" "redis://127.0.0.1:6379/0"
Set-EnvValue "CELERY_BROKER_URL" "redis://127.0.0.1:6379/1"
Set-EnvValue "CELERY_RESULT_BACKEND" "redis://127.0.0.1:6379/2"
$hosts = @("localhost", "127.0.0.1", $env:COMPUTERNAME.ToLower())
$existing = Get-EnvValue "ALLOWED_HOSTS"
if ($existing) { $hosts += ($existing -split ",") | ForEach-Object { $_.Trim() } }
if ($TsHost) {
    $hosts += $TsHost
    Set-EnvValue "CSRF_TRUSTED_ORIGINS" "https://$TsHost"
}
Set-EnvValue "ALLOWED_HOSTS" (($hosts | Where-Object { $_ } | Select-Object -Unique) -join ",")
if (-not (Get-EnvValue "ORCHESTRATOR_URL")) { Set-EnvValue "ORCHESTRATOR_URL" "http://127.0.0.1:8000" }
Ok "Wrote $EnvFile (R2 keys etc. are kept; copy them from the old machine if missing)"

# ---------------------------------------------------------------------------
Step "7/9 Python venv + packages + migrations"
$Venv = Join-Path $ProjectDir "venv"
$VenvPy = Join-Path $Venv "Scripts\python.exe"
if ((Test-Path $VenvPy) -and -not ((& $VenvPy --version) -match "3\.12")) {
    Warn "Existing venv is not Python 3.12 (copied from another machine?) - recreating it"
    Remove-Item -Recurse -Force $Venv
}
if (-not (Test-Path $VenvPy)) { & $PyExe -m venv $Venv }
& $VenvPy -m pip install --upgrade pip --quiet
& $VenvPy -m pip install -r (Join-Path $ProjectDir "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "pip install failed." }
Push-Location $ProjectDir
& $VenvPy manage.py migrate --noinput
if ($LASTEXITCODE -ne 0) { Pop-Location; throw "migrate failed." }
Pop-Location
Ok "Packages installed, database migrated"

# ---------------------------------------------------------------------------
Step "8/9 Windows Firewall: allow TCP 8000"
if (-not (Get-NetFirewallRule -DisplayName "TikTok Orchestrator 8000" -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName "TikTok Orchestrator 8000" -Direction Inbound -Protocol TCP -LocalPort 8000 -Action Allow | Out-Null
}
Ok "Port 8000 open"

# ---------------------------------------------------------------------------
Step "9/9 Tailscale Funnel -> localhost:8000"
if (Test-Path $TsExe) {
    & $TsExe funnel --bg 8000
    if ($TsHost) { Ok "Public URL: https://$TsHost" }
} else {
    Warn "Tailscale not found - skipped. Install it, then run: tailscale funnel --bg 8000"
}

Write-Host ""
Write-Host "=====================================================" -ForegroundColor Green
Write-Host " Setup finished. Start everything with: start_server2019.bat" -ForegroundColor Green
Write-Host " Create an admin login: venv\Scripts\python manage.py createsuperuser" -ForegroundColor Green
Write-Host "=====================================================" -ForegroundColor Green
