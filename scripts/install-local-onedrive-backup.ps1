# Trading Bot evidence backup -> existing Windows OneDrive sync folder.
# Automatic bounded downloader using Windows' ALREADY authenticated OneDrive sync. No new Microsoft login.
# Password stored encrypted with Windows DPAPI for the current user only.
param([switch]$RunBackup, [switch]$SelfTest, [switch]$SkipScheduling,
      [ValidateRange(24, 720)][int]$MinHoursBetweenBackups = 72,
      [string]$TargetDirectory = '')
$ErrorActionPreference = 'Stop'
$baseUrl = 'https://trading-remote.onrender.com'
$appDir = Join-Path $env:LOCALAPPDATA 'TradingBotBackup'
# OneDrive for Business is already signed in on this Windows user profile.
# Never read, export or reuse Microsoft's OneDrive client credentials.
$oneDriveRoot = if ([string]::IsNullOrWhiteSpace($env:OneDriveCommercial)) {
    Join-Path $env:USERPROFILE 'OneDrive - Straye AS'
} else { $env:OneDriveCommercial }
if ([string]::IsNullOrWhiteSpace($TargetDirectory)) {
    $TargetDirectory = Join-Path $oneDriveRoot 'AI\TR bots\Lagring'
}
$target = Join-Path $TargetDirectory 'Backups'
$credFile = Join-Path $appDir 'dashboard-password.dpapi'
$receiptFile = Join-Path $appDir 'last-verified-local-backup.json'
$scriptPath = Join-Path $appDir 'install-local-onedrive-backup.ps1'
$taskName = 'TradingBot-OneDrive-PAPER-Backup'

function Assert-Archive([string]$File, [string]$ExpectedSha) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    # Stream SHA256 directly so Windows PowerShell does not depend on discovery
    # of the Get-FileHash module when launched from a different PowerShell host.
    $archiveStream = [System.IO.File]::OpenRead($File)
    try {
        $archiveHash = [System.Security.Cryptography.SHA256]::Create()
        try {
            $actualSha = [BitConverter]::ToString($archiveHash.ComputeHash($archiveStream)).Replace('-', '').ToLowerInvariant()
        } finally { $archiveHash.Dispose() }
    } finally { $archiveStream.Dispose() }
    if ([string]::IsNullOrWhiteSpace($ExpectedSha) -or $actualSha -ne $ExpectedSha) {
        throw 'Nedlastingen besto ikke SHA256-kontrollen.'
    }
    $zip = [System.IO.Compression.ZipFile]::OpenRead($File)
    try {
        $required = @('learning_v3.sqlite','runtime_audit.sqlite','broker_history.sqlite','alpaca_edge_v49.sqlite')
        $optional = @('market_discovery.sqlite')
        $allowed = $required + $optional
        if ($zip.Entries.Count -lt ($required.Count + 1) -or
            $zip.Entries.Count -gt ($allowed.Count + 1)) {
            throw 'Backupen inneholder uventet antall filer.'
        }
        $zipNames = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::Ordinal)
        foreach ($e in $zip.Entries) {
            if ($e.FullName -cnotin (@('manifest.json') + $allowed) -or
                -not $zipNames.Add($e.FullName)) {
                throw 'Backupen inneholder uventede eller dupliserte filer.'
            }
        }
        $manifestEntry = $zip.GetEntry('manifest.json')
        if ($null -eq $manifestEntry -or $manifestEntry.Length -gt 1048576) {
            throw 'Backupen mangler et gyldig manifest.'
        }
        $manifestStream = $manifestEntry.Open()
        try {
            $reader = New-Object System.IO.StreamReader($manifestStream)
            try { $manifest = $reader.ReadToEnd() | ConvertFrom-Json }
            finally { $reader.Dispose() }
        } finally { $manifestStream.Dispose() }
        $files = @($manifest.files)
        if ($manifest.format -cne 'tradingbot-paper-evidence-v1' -or
            $manifest.mode -cne 'PAPER' -or $files.Count -lt $required.Count -or
            $files.Count -gt $allowed.Count -or $zip.Entries.Count -ne ($files.Count + 1)) {
            throw 'Backupmanifestet er ugyldig eller ikke PAPER.'
        }
        $manifestNames = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::Ordinal)
        foreach ($entry in $files) {
            if ($entry.name -isnot [string] -or $entry.name -cnotin $allowed -or
                -not $manifestNames.Add($entry.name) -or -not $zipNames.Contains($entry.name)) {
                throw 'Manifestet inneholder uventede eller dupliserte databaser.'
            }
        }
        foreach ($name in $required) {
            if (-not $manifestNames.Contains($name) -or -not $zipNames.Contains($name)) {
                throw 'En obligatorisk database mangler i backupen.'
            }
        }
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try {
            foreach ($entry in $files) {
                $name = [string]$entry.name
                $e = $zip.GetEntry($name)
                if ($null -eq $e) {
                    throw 'Databasen mangler i backupen.'
                }
                [long]$declaredBytes = 0
                if (-not [long]::TryParse([string]$entry.bytes, [ref]$declaredBytes) -or
                    $declaredBytes -lt 0 -or $e.Length -gt 805306368 -or
                    $e.Length -ne $declaredBytes -or [string]$entry.sha256 -cnotmatch '^[a-f0-9]{64}$') {
                    throw 'Databasefilen har ugyldig stoerrelse.'
                }
                $stream = $e.Open()
                try {
                    $digest = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-','').ToLowerInvariant()
                } finally { $stream.Dispose() }
                if ($digest -cne [string]$entry.sha256) {
                    throw 'En database besto ikke SHA256-kontrollen.'
                }
            }
        } finally { $sha.Dispose() }
    } finally { $zip.Dispose() }
}

function Invoke-Backup {
    if (-not (Test-Path -LiteralPath $oneDriveRoot -PathType Container)) {
        throw 'OneDrive for Business-mappen finnes ikke paa denne PC-en.'
    }
    if (-not (Test-Path -LiteralPath $credFile -PathType Leaf)) {
        throw 'Ingen lokalt lagret Trading Bot-innlogging. Kjoer installasjonskommandoen.'
    }
    New-Item -Path $target -ItemType Directory -Force | Out-Null
    # A sealed, SHA256-verified local archive may be reused during the next
    # three days. Avoid downloading 800+ MB raw SQLite daily from Render.
    if (Test-Path -LiteralPath $receiptFile -PathType Leaf) {
        try {
            $last = Get-Content -LiteralPath $receiptFile -Raw | ConvertFrom-Json
            $localPath = [IO.Path]::GetFullPath([string]$last.path)
            $safeRoot = [IO.Path]::GetFullPath($target).TrimEnd([char]'\') + [IO.Path]::DirectorySeparatorChar
            if ($localPath.StartsWith($safeRoot, [StringComparison]::OrdinalIgnoreCase) -and
                (Test-Path -LiteralPath $localPath -PathType Leaf) -and
                ([string]$last.sha256 -cmatch '^[a-f0-9]{64}
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { $password = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
    $http = New-Object Microsoft.PowerShell.Commands.WebRequestSession
    try {
        $null = Invoke-WebRequest -Uri "$baseUrl/login" -Method POST -Body @{password=$password} -WebSession $http -UseBasicParsing -TimeoutSec 30
    } finally {
        Remove-Variable password -ErrorAction SilentlyContinue
    }
    # Keep unfinished downloads OUTSIDE the OneDrive sync directory.
    $temp = Join-Path $env:TEMP ('.trbot-' + [Guid]::NewGuid().ToString('N') + '.partial')
    try {
        # Build ZIP in the cloud first, then transfer it only once it is ready.
        $started = Invoke-RestMethod -Uri "$baseUrl/api/evidence-backup/start" -Method POST -WebSession $http -ContentType 'application/json' -Body '{}' -TimeoutSec 40
        $jobId = [string]$started.id
        if (-not $jobId -or $started.phase -notin @('ready','building')) {
            throw ('Backup ble ikke startet: ' + [string]$started.error)
        }
        $deadline = (Get-Date).AddMinutes(18)
        $status = $started
        while ($status.phase -eq 'building' -and (Get-Date) -lt $deadline) {
            Start-Sleep -Seconds 6
            $status = Invoke-RestMethod -Uri "$baseUrl/api/evidence-backup/status" -WebSession $http -TimeoutSec 30
            if ([string]$status.id -ne $jobId) { throw 'Backupjobb-ID endret. Ingen data ble lastet ned.' }
            Write-Host ('Backup forberedes i Render ... ' + $status.phase)
        }
        if ($status.phase -ne 'ready') {
            throw ('Backup ikke klar: ' + [string]$status.error)
        }
        Write-Host ('ZIP er klar: ' + [math]::Round(([double]$status.size_bytes / 1MB), 1) + ' MiB. Laster ned én gang.')
        $resp = Invoke-WebRequest -Uri "$baseUrl/api/evidence-backup" -WebSession $http -OutFile $temp -PassThru -UseBasicParsing -TimeoutSec 900
        if ($resp.StatusCode -ne 200) { throw 'Render svarte ikke med en gyldig sikkerhetskopi.' }
        $hashHeader = [string]$resp.Headers['X-TradingBot-SHA256']
        Assert-Archive -File $temp -ExpectedSha $hashHeader
        $stamp = (Get-Date).ToUniversalTime().ToString('yyyyMMdd_HHmmss')
        $dest = Join-Path $target ('TradingBot_EVIDENCE_' + $stamp + 'UTC.zip')
        if (Test-Path -LiteralPath $dest) { throw 'Backup med samme filnavn finnes allerede.' }
        Move-Item -LiteralPath $temp -Destination $dest
        # Remember only the local path and SHA (never OAuth, passwords or broker keys).
        $receipt = @{ path = $dest; sha256 = $hashHeader.ToLowerInvariant();
                      verified_at_utc = (Get-Date).ToUniversalTime().ToString('o') } | ConvertTo-Json -Compress
        $receiptTemp = $receiptFile + '.partial'
        try {
            [IO.File]::WriteAllText($receiptTemp, $receipt)
            Move-Item -LiteralPath $receiptTemp -Destination $receiptFile -Force
        } finally {
            if (Test-Path -LiteralPath $receiptTemp) { Remove-Item -LiteralPath $receiptTemp -Force }
        }
        Write-Host ('BACKUP OK: ' + $dest) -ForegroundColor Green
        Write-Host 'Windows OneDrive synkroniserer filen naar PC-en er paalogget og online.'
        return $dest
    } finally {
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force }
    }
}

if ($SelfTest) {
    # No disk writes, network requests, credential prompts or scheduling.
    if ($baseUrl -ne 'https://trading-remote.onrender.com') { throw 'Ugyldig endpoint.' }
    if (-not $target.EndsWith('AI\TR bots\Lagring\Backups', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Feil maalmappe.'
    }
    if ($MinHoursBetweenBackups -lt 24) { throw 'For hyppig backup.' }
    Write-Host 'OneDrive automatic local backup self-test OK' -ForegroundColor Green
    return
}

New-Item -Path $appDir -ItemType Directory -Force | Out-Null
if ($RunBackup) {
    $lock = New-Object Threading.Mutex($false, 'Local\TradingBot-OneDrive-PAPER-Backup')
    $locked = $false
    try {
        $locked = $lock.WaitOne(0)
        if (-not $locked) { Write-Host 'Backup er allerede i gang.'; return }
        $null = Invoke-Backup
    } catch { Write-Error ('Backup mislyktes: ' + $_.Exception.Message); exit 1 }
    finally {
        if ($locked) { $lock.ReleaseMutex() }
        $lock.Dispose()
    }
    return
}

if (-not (Test-Path -LiteralPath $oneDriveRoot -PathType Container)) {
    throw 'OneDrive - Straye AS er ikke synkronisert paa PC-en. Ingen endringer gjort.'
}
$setupDir = Join-Path $TargetDirectory 'Oppsett'
New-Item -Path $setupDir -ItemType Directory -Force | Out-Null
$savedScript = Join-Path $setupDir 'install-local-onedrive-backup.ps1'
foreach ($destination in @($scriptPath, $savedScript)) {
    if ([IO.Path]::GetFullPath($PSCommandPath) -ne [IO.Path]::GetFullPath($destination)) {
        Copy-Item -LiteralPath $PSCommandPath -Destination $destination -Force
    }
}
$sourceBat = Join-Path $PSScriptRoot 'Hent_TradingBot_til_OneDrive.bat'
$savedBat = Join-Path $setupDir 'Hent_TradingBot_til_OneDrive.bat'
if ((Test-Path -LiteralPath $sourceBat) -and
    [IO.Path]::GetFullPath($sourceBat) -ne [IO.Path]::GetFullPath($savedBat)) {
    Copy-Item -LiteralPath $sourceBat -Destination $savedBat -Force
}
Write-Host 'Trading Bot - sikkerhetskopi til eksisterende OneDrive' -ForegroundColor Cyan
Write-Host ('Lagringsmappe: ' + $target)
Write-Host 'Bruker OneDrive-programmet som allerede er innlogget. Ingen Microsoft-app kobles til Render.'
if (-not (Test-Path -LiteralPath $credFile -PathType Leaf)) {
    $secure = Read-Host 'Skriv Trading Bot-passordet (ikke OneDrive-passord)' -AsSecureString
    $secure | ConvertFrom-SecureString | Set-Content -LiteralPath $credFile -Encoding UTF8
} else {
    Write-Host 'Bruker eksisterende sikkert lagret Trading Bot-innlogging.' -ForegroundColor Green
}
if (-not $SkipScheduling) {
    # Current Windows user's task: no Microsoft OAuth, elevated privileges or
    # reusable cloud refresh token. Trigger at logon and daily; skip unchanged
    # verified archives for 72 hours to protect Render's bandwidth allowance.
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $args = '-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' +
            $scriptPath.Replace('"','') + '" -RunBackup -TargetDirectory "' +
            $TargetDirectory.Replace('"','') + '" -MinHoursBetweenBackups ' + $MinHoursBetweenBackups
    $taskAction = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $args
    $taskDaily = New-ScheduledTaskTrigger -Daily -At '08:15'
    $taskLogon = New-ScheduledTaskTrigger -AtLogOn -User $identity
    $taskSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 3)
    $taskPrincipal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $taskName -Action $taskAction -Trigger @($taskDaily,$taskLogon) -Settings $taskSettings -Principal $taskPrincipal -Force | Out-Null
    Write-Host ('AUTOMATISK BACKUP PLANLAGT: ' + $taskName + ' / daglig og ved Windows-paalogging.') -ForegroundColor Green
    Write-Host ('Nytt uttrekk hoyst hver ' + $MinHoursBetweenBackups + '. time, med nett-/kapasitetsvern fra Render.')
}
Write-Host 'Tester komplett sikkerhetskopi fra Render (ingen Microsoft-innlogging) ...'
try {
    $null = Invoke-Backup
    Write-Host 'FERDIG: Verifisert kopi lagret lokalt i OneDrive-mappen.' -ForegroundColor Green
} catch {
    Write-Warning ('Foerste backup ble ikke verifisert: ' + $_.Exception.Message)
    Write-Warning 'Ingen serverdata er slettet. Den planlagte jobben prover igjen ved neste kjoering.'
}
Write-Host 'OneDrive synkroniserer videre naar Windows er paalogget og PC-en har nett.'
Write-Host ('Manuell backup: Hent_TradingBot_til_OneDrive.bat i ' + $setupDir)
) -and
                ((Get-Date).ToUniversalTime() - (Get-Item -LiteralPath $localPath).LastWriteTimeUtc).TotalHours -lt $MinHoursBetweenBackups) {
                Assert-Archive -File $localPath -ExpectedSha ([string]$last.sha256)
                Write-Host ('Eksisterende verifisert backup er fersk: ' + $localPath) -ForegroundColor Green
                return $localPath
            }
        } catch {
            Write-Warning 'Tidligere lokal backup kunne ikke verifiseres. Proever en ny, uten aa slette den gamle.'
        }
    }
    $secure = (Get-Content -LiteralPath $credFile -Raw).Trim() | ConvertTo-SecureString
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { $password = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
    $http = New-Object Microsoft.PowerShell.Commands.WebRequestSession
    try {
        $null = Invoke-WebRequest -Uri "$baseUrl/login" -Method POST -Body @{password=$password} -WebSession $http -UseBasicParsing -TimeoutSec 30
    } finally {
        Remove-Variable password -ErrorAction SilentlyContinue
    }
    # Keep unfinished downloads OUTSIDE the OneDrive sync directory.
    $temp = Join-Path $env:TEMP ('.trbot-' + [Guid]::NewGuid().ToString('N') + '.partial')
    try {
        # Build ZIP in the cloud first, then transfer it only once it is ready.
        $started = Invoke-RestMethod -Uri "$baseUrl/api/evidence-backup/start" -Method POST -WebSession $http -ContentType 'application/json' -Body '{}' -TimeoutSec 40
        $jobId = [string]$started.id
        if (-not $jobId -or $started.phase -notin @('ready','building')) {
            throw ('Backup ble ikke startet: ' + [string]$started.error)
        }
        $deadline = (Get-Date).AddMinutes(18)
        $status = $started
        while ($status.phase -eq 'building' -and (Get-Date) -lt $deadline) {
            Start-Sleep -Seconds 6
            $status = Invoke-RestMethod -Uri "$baseUrl/api/evidence-backup/status" -WebSession $http -TimeoutSec 30
            if ([string]$status.id -ne $jobId) { throw 'Backupjobb-ID endret. Ingen data ble lastet ned.' }
            Write-Host ('Backup forberedes i Render ... ' + $status.phase)
        }
        if ($status.phase -ne 'ready') {
            throw ('Backup ikke klar: ' + [string]$status.error)
        }
        Write-Host ('ZIP er klar: ' + [math]::Round(([double]$status.size_bytes / 1MB), 1) + ' MiB. Laster ned én gang.')
        $resp = Invoke-WebRequest -Uri "$baseUrl/api/evidence-backup" -WebSession $http -OutFile $temp -PassThru -UseBasicParsing -TimeoutSec 900
        if ($resp.StatusCode -ne 200) { throw 'Render svarte ikke med en gyldig sikkerhetskopi.' }
        $hashHeader = [string]$resp.Headers['X-TradingBot-SHA256']
        Assert-Archive -File $temp -ExpectedSha $hashHeader
        $stamp = (Get-Date).ToUniversalTime().ToString('yyyyMMdd_HHmmss')
        $dest = Join-Path $target ('TradingBot_EVIDENCE_' + $stamp + 'UTC.zip')
        if (Test-Path -LiteralPath $dest) { throw 'Backup med samme filnavn finnes allerede.' }
        Move-Item -LiteralPath $temp -Destination $dest
        Write-Host ('BACKUP OK: ' + $dest) -ForegroundColor Green
        return $dest
    } finally {
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force }
    }
}

if ($SelfTest) {
    # Test installation script without changing PC, logging in or scheduling jobs.
    if ($baseUrl -ne 'https://trading-remote.onrender.com') { throw 'Ugyldig endpoint.' }
    if ($target -notlike '*OneDrive - Straye AS\AI\tradingbot\Backups') { throw 'Feil maalmappe.' }
    Write-Host 'Backup script self-test OK' -ForegroundColor Green
    return
}

New-Item -Path $appDir -ItemType Directory -Force | Out-Null
if ($RunBackup) {
    try { $null = Invoke-Backup }
    catch { Write-Error ('Backup mislyktes: ' + $_.Exception.Message); exit 1 }
    return
}

if (-not (Test-Path -LiteralPath $oneDriveRoot -PathType Container)) {
    throw 'OneDrive - Straye AS er ikke synkronisert paa PC-en. Ingen endringer gjort.'
}
$setupDir = Join-Path $TargetDirectory 'Oppsett'
New-Item -Path $setupDir -ItemType Directory -Force | Out-Null
$savedScript = Join-Path $setupDir 'install-local-onedrive-backup.ps1'
foreach ($destination in @($scriptPath, $savedScript)) {
    if ([IO.Path]::GetFullPath($PSCommandPath) -ne [IO.Path]::GetFullPath($destination)) {
        Copy-Item -LiteralPath $PSCommandPath -Destination $destination -Force
    }
}
$sourceBat = Join-Path $PSScriptRoot 'Hent_TradingBot_til_OneDrive.bat'
$savedBat = Join-Path $setupDir 'Hent_TradingBot_til_OneDrive.bat'
if ((Test-Path -LiteralPath $sourceBat) -and
    [IO.Path]::GetFullPath($sourceBat) -ne [IO.Path]::GetFullPath($savedBat)) {
    Copy-Item -LiteralPath $sourceBat -Destination $savedBat -Force
}
Write-Host 'Trading Bot - sikkerhetskopi til eksisterende OneDrive' -ForegroundColor Cyan
Write-Host ('Lagringsmappe: ' + $target)
Write-Host 'Bruker OneDrive-programmet som allerede er innlogget. Ingen Microsoft-app kobles til Render.'
if (-not (Test-Path -LiteralPath $credFile -PathType Leaf)) {
    $secure = Read-Host 'Skriv Trading Bot-passordet (ikke OneDrive-passord)' -AsSecureString
    $secure | ConvertFrom-SecureString | Set-Content -LiteralPath $credFile -Encoding UTF8
} else {
    Write-Host 'Bruker eksisterende sikkert lagret Trading Bot-innlogging.' -ForegroundColor Green
}
Write-Host 'Tester full sikkerhetskopiering mot Render ...'
$null = Invoke-Backup
Write-Host 'FERDIG: Verifisert sikkerhetskopi lagret i OneDrive-mappen paa PC-en.' -ForegroundColor Green
Write-Host 'OneDrive-programmet synkroniserer filen til skyen naar det er aktivt.'
Write-Host ('Kjoer Hent_TradingBot_til_OneDrive.bat i ' + $setupDir + ' naar du vil hente en ny kopi.')
