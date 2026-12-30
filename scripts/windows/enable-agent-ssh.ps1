<#
.SYNOPSIS
  Make this Windows machine usable by agents over SSH on the tailnet,
  with post-quantum (PQC) key exchange only.

.DESCRIPTION
  Run as Administrator in Windows PowerShell 5.1 (or pwsh). Safe to run again:
  each step checks the current state first.

  Steps:
    1  Admin check, log to C:\ProgramData\agent-ssh\setup.log
    2  Collect the public keys to authorize
    3  Find or install OpenSSH Server (winget Microsoft.OpenSSH.Preview,
       then the GitHub MSI, then Add-WindowsCapability with a timeout)
    4  Make sure the one "sshd" service points to the chosen sshd.exe
    5  Make sure sshd_config and the ed25519 host key exist
    6  Find the PQC key exchange algorithms that this sshd supports
    7  Write a managed block at the top of sshd_config, check it with sshd -t
    8  Firewall: TCP 22 only from the tailnet
    9  DefaultShell
   10  Authorized keys (administrators_authorized_keys and ~\.ssh)
   11  Restart sshd with a timeout, startup type Automatic
   12  Summary and the ssh command to test

.PARAMETER PublicKey
  More public key lines to authorize (added to the default key).
.PARAMETER PublicKeyUrl
  URLs that return public key lines (for example https://github.com/<user>.keys).
.PARAMETER NoDefaultKey
  Do not authorize the built-in default agent key.
.PARAMETER UseInbox
  Do not install Microsoft.OpenSSH.Preview; use the Windows capability.
.PARAMETER Shell
  Path of the default shell. Default: pwsh 7 if installed, else powershell.exe.
.PARAMETER InstallTimeoutSec
  Timeout for each install method. Default 600 s.
#>
[CmdletBinding()]
param(
    [string[]]$PublicKey = @(),
    [string[]]$PublicKeyUrl = @(),
    [switch]$NoDefaultKey,
    [switch]$UseInbox,
    [string]$Shell = '',
    [int]$InstallTimeoutSec = 600
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# Agent public key (28palomas-rtx3090 harness). Public key only, no secret.
$DefaultKey = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIG9un/arOQYElXlcGecEgIPH/3lE3+yhXTeeg2eK0wj4 agent@28palomas-rtx3090'

$PqcKexWanted = @('mlkem768x25519-sha256', 'sntrup761x25519-sha512', 'sntrup761x25519-sha512@openssh.com')
$CiphersWanted = @('chacha20-poly1305@openssh.com', 'aes256-gcm@openssh.com')
$MacsWanted = @('hmac-sha2-512-etm@openssh.com', 'hmac-sha2-256-etm@openssh.com')

$LogDir = 'C:\ProgramData\agent-ssh'
$LogFile = Join-Path $LogDir 'setup.log'
$SshData = 'C:\ProgramData\ssh'
$SshdConfig = Join-Path $SshData 'sshd_config'
$PreviewDir = Join-Path $env:ProgramFiles 'OpenSSH'
$InboxDir = Join-Path $env:WINDIR 'System32\OpenSSH'
$FwRuleName = 'agent-ssh-tailnet-22'
$SidSystem = 'S-1-5-18'
$SidAdmins = 'S-1-5-32-544'
$TotalSteps = 12
$script:StepNo = 0

function Step([string]$Text) {
    $script:StepNo++
    Write-Host ''
    Write-Host ('[{0}/{1}] {2}  ({3})' -f $script:StepNo, $TotalSteps, $Text, (Get-Date -Format 'HH:mm:ss')) -ForegroundColor Cyan
}
function Info([string]$Text) { Write-Host ('      ' + $Text) }
function Warn([string]$Text) { Write-Host ('      WARNING: ' + $Text) -ForegroundColor Yellow }

function Quote-Arg([string]$a) {
    if ($a -eq '') { return '""' }
    if ($a -match '[\s"]') { return '"' + ($a -replace '"', '\"') + '"' }
    return $a
}

# Run a native program with a timeout. Never throws on stderr output.
function Invoke-Exe {
    param([string]$File, [string[]]$Arguments = @(), [int]$TimeoutSec = 120)
    $id = [guid]::NewGuid().ToString('N')
    $out = Join-Path $LogDir "run-$id.out"
    $err = Join-Path $LogDir "run-$id.err"
    $sp = @{ FilePath = $File; NoNewWindow = $true; PassThru = $true
             RedirectStandardOutput = $out; RedirectStandardError = $err }
    if ($Arguments.Count -gt 0) { $sp.ArgumentList = (($Arguments | ForEach-Object { Quote-Arg $_ }) -join ' ') }
    $p = Start-Process @sp
    $null = $p.Handle   # PS 5.1: keep the handle so ExitCode is available
    $timedOut = -not $p.WaitForExit($TimeoutSec * 1000)
    if ($timedOut) { try { $p.Kill() } catch { } ; Start-Sleep -Seconds 1 }
    else { $p.WaitForExit() }
    $o = ''; $e = ''
    if (Test-Path $out) { $o = [IO.File]::ReadAllText($out); Remove-Item $out -Force -ErrorAction SilentlyContinue }
    if (Test-Path $err) { $e = [IO.File]::ReadAllText($err); Remove-Item $err -Force -ErrorAction SilentlyContinue }
    $code = -1
    if (-not $timedOut) { $code = $p.ExitCode }
    return [pscustomobject]@{ Code = $code; Out = $o; Err = $e; All = ($o + $e); TimedOut = $timedOut }
}

function Write-Ascii([string]$Path, [string]$Text) {
    # No BOM: sshd does not read UTF-16 or a BOM.
    [IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.ASCIIEncoding))
}

function Set-StrictAcl([string]$Path, [string[]]$Sids) {
    $null = Invoke-Exe 'icacls.exe' @($Path, '/inheritance:r')
    foreach ($s in $Sids) { $null = Invoke-Exe 'icacls.exe' @($Path, '/grant', "*${s}:F") }
    # Remove the inherited groups that icacls can leave as explicit entries.
    foreach ($s in @('S-1-5-11', 'S-1-5-32-545', 'S-1-1-0')) {
        if ($Sids -notcontains $s) { $null = Invoke-Exe 'icacls.exe' @($Path, '/remove:g', "*$s") }
    }
}

function Get-SshdService {
    return Get-CimInstance -ClassName Win32_Service -Filter "Name='sshd'" -ErrorAction SilentlyContinue
}

function Get-ExeFromPathName([string]$PathName) {
    if (-not $PathName) { return '' }
    if ($PathName.StartsWith('"')) { return $PathName.Substring(1, $PathName.IndexOf('"', 1) - 1) }
    return ($PathName -split ' ')[0]
}

function Wait-ServiceState([string]$Name, [string]$State, [int]$TimeoutSec) {
    $t0 = Get-Date
    while (((Get-Date) - $t0).TotalSeconds -lt $TimeoutSec) {
        $s = Get-Service -Name $Name -ErrorAction SilentlyContinue
        if ($s -and $s.Status.ToString() -eq $State) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

# sc.exe returns at once; we poll. Restart-Service can hang, so we do not use it.
function Stop-SshdSafe {
    $s = Get-Service sshd -ErrorAction SilentlyContinue
    if (-not $s -or $s.Status -eq 'Stopped') { return }
    Info 'Stopping sshd (timeout 30 s)...'
    $null = Invoke-Exe 'sc.exe' @('stop', 'sshd') 30
    if (-not (Wait-ServiceState 'sshd' 'Stopped' 30)) {
        Warn 'sshd did not stop in 30 s; killing the sshd process.'
        Get-Process -Name sshd -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        if (-not (Wait-ServiceState 'sshd' 'Stopped' 15)) { throw 'sshd does not stop. Reboot, then run this script again.' }
    }
}
function Start-SshdSafe {
    Info 'Starting sshd (timeout 45 s)...'
    $r = Invoke-Exe 'sc.exe' @('start', 'sshd') 30
    if (-not (Wait-ServiceState 'sshd' 'Running' 45)) {
        throw ("sshd did not start. sc.exe said: " + $r.All.Trim() + "`nSee the Event Viewer: Applications and Services Logs > OpenSSH > Operational.")
    }
}

function Find-Winget {
    $c = Get-Command winget.exe -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    $p = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps\winget.exe'
    if (Test-Path $p) { return $p }
    $d = Get-ChildItem -Path (Join-Path $env:ProgramFiles 'WindowsApps') -Filter 'Microsoft.DesktopAppInstaller_*_x64__8wekyb3d8bbwe' -Directory -ErrorAction SilentlyContinue |
        Sort-Object Name -Descending | Select-Object -First 1
    if ($d -and (Test-Path (Join-Path $d.FullName 'winget.exe'))) { return (Join-Path $d.FullName 'winget.exe') }
    return ''
}

function Install-ViaWinget {
    $wg = Find-Winget
    if (-not $wg) { Info 'winget not found.'; return $false }
    Info "winget: $wg"
    Info "Running winget install Microsoft.OpenSSH.Preview (timeout $InstallTimeoutSec s)..."
    $r = Invoke-Exe $wg @('install', '--id', 'Microsoft.OpenSSH.Preview', '-e', '--silent', '--source', 'winget',
        '--accept-source-agreements', '--accept-package-agreements') $InstallTimeoutSec
    Info ('winget exit code: ' + $r.Code + $(if ($r.TimedOut) { ' (TIMED OUT)' } else { '' }))
    $tail = ($r.All -split "`r?`n" | Where-Object { $_ -match '\w' } | Select-Object -Last 5) -join ' | '
    if ($tail) { Info "winget: $tail" }
    return (Test-Path (Join-Path $PreviewDir 'sshd.exe'))
}

function Install-ViaGithubMsi {
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        $arch = 'Win64'
        if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { $arch = 'ARM64' }
        Info 'Asking GitHub for the newest Win32-OpenSSH MSI...'
        $rel = Invoke-RestMethod -UseBasicParsing -TimeoutSec 60 -Uri 'https://api.github.com/repos/PowerShell/Win32-OpenSSH/releases?per_page=10'
        $asset = $null
        foreach ($x in $rel) {
            $asset = $x.assets | Where-Object { $_.name -like "OpenSSH-$arch-v*.msi" } | Select-Object -First 1
            if ($asset) { Info ('Release: ' + $x.tag_name); break }
        }
        if (-not $asset) { Info 'No MSI found on GitHub.'; return $false }
        $msi = Join-Path $LogDir $asset.name
        Info ('Downloading ' + $asset.browser_download_url)
        Invoke-WebRequest -UseBasicParsing -TimeoutSec 300 -Uri $asset.browser_download_url -OutFile $msi
        Info "Running msiexec (timeout $InstallTimeoutSec s)..."
        $r = Invoke-Exe 'msiexec.exe' @('/i', $msi, '/qn', '/norestart', '/l*v', (Join-Path $LogDir 'openssh-msi.log')) $InstallTimeoutSec
        Info ('msiexec exit code: ' + $r.Code + $(if ($r.TimedOut) { ' (TIMED OUT)' } else { '' }))
    } catch {
        Warn ('GitHub MSI install failed: ' + $_.Exception.Message)
    }
    return (Test-Path (Join-Path $PreviewDir 'sshd.exe'))
}

function Install-ViaCapability {
    Info "Add-WindowsCapability OpenSSH.Server in a background job (timeout $InstallTimeoutSec s)."
    Info 'This uses Windows Update or WSUS and can hang; the timeout stops the wait.'
    $job = Start-Job -ScriptBlock {
        $cap = Get-WindowsCapability -Online -Name 'OpenSSH.Server*' | Select-Object -First 1
        if ($cap.State -ne 'Installed') { Add-WindowsCapability -Online -Name $cap.Name | Out-Null }
        (Get-WindowsCapability -Online -Name 'OpenSSH.Server*' | Select-Object -First 1).State.ToString()
    }
    $done = Wait-Job -Job $job -Timeout $InstallTimeoutSec
    if (-not $done) {
        Stop-Job -Job $job -ErrorAction SilentlyContinue
        Remove-Job -Job $job -Force -ErrorAction SilentlyContinue
        throw ("Add-WindowsCapability did not finish in $InstallTimeoutSec s (Windows Update/WSUS hang). " +
               'DISM can continue in the background. Fix: install winget (App Installer) or download ' +
               'OpenSSH-Win64-v*.msi from https://github.com/PowerShell/Win32-OpenSSH/releases, then run this script again.')
    }
    try { $state = Receive-Job -Job $job } catch { Warn $_.Exception.Message; $state = 'error' }
    Remove-Job -Job $job -Force -ErrorAction SilentlyContinue
    Info "Capability state: $state"
    return (Test-Path (Join-Path $InboxDir 'sshd.exe'))
}

$transcript = $false
$exitCode = 0
try {
    # ---------------------------------------------------------------- 1
    Step 'Check Administrator rights and start the log'
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $isAdmin = (New-Object Security.Principal.WindowsPrincipal($id)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $isAdmin) {
        Write-Host 'ERROR: Run this script as Administrator (right-click PowerShell > Run as administrator).' -ForegroundColor Red
        exit 1
    }
    New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
    try { Start-Transcript -Path $LogFile -Append | Out-Null; $transcript = $true } catch { Warn ('No transcript: ' + $_.Exception.Message) }
    Info ('User: ' + $id.Name + '   Host: ' + $env:COMPUTERNAME + '   PowerShell: ' + $PSVersionTable.PSVersion)
    Info "Log: $LogFile"

    # ---------------------------------------------------------------- 2
    Step 'Collect the public keys to authorize'
    $keys = New-Object System.Collections.Generic.List[string]
    $cand = @()
    if (-not $NoDefaultKey) { $cand += $DefaultKey }
    $cand += $PublicKey
    foreach ($u in $PublicKeyUrl) {
        Info "Downloading keys from $u"
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        $cand += ((Invoke-WebRequest -UseBasicParsing -TimeoutSec 60 -Uri $u).Content -split "`r?`n")
    }
    $keyRe = '^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com) [A-Za-z0-9+/=]+( .*)?$'
    foreach ($k in $cand) {
        $k = ([string]$k).Trim()
        if (-not $k -or $k.StartsWith('#')) { continue }
        if ($k -notmatch $keyRe) { Warn "Not a public key line, skipped: $k"; continue }
        $keys.Add($k)
    }
    if ($keys.Count -eq 0) { throw 'No public key to authorize.' }
    Info ("{0} key(s)." -f $keys.Count)

    # ---------------------------------------------------------------- 3
    Step 'Find or install OpenSSH Server'
    $svc = Get-SshdService
    $svcExe = ''
    if ($svc) { $svcExe = Get-ExeFromPathName $svc.PathName; Info "Existing sshd service: $svcExe ($($svc.State))" }
    $previewExe = Join-Path $PreviewDir 'sshd.exe'
    $inboxExe = Join-Path $InboxDir 'sshd.exe'
    if (Test-Path $previewExe) {
        Info "Found $previewExe; no install."
    } elseif ((Test-Path $inboxExe) -and $UseInbox) {
        Info "Found $inboxExe (-UseInbox); no install."
    } else {
        $ok = $false
        if (-not $UseInbox) {
            # The MSI cannot register "sshd" if the inbox service has that name.
            if ($svc -and $svcExe -and ($svcExe -notlike "$PreviewDir*")) {
                Info 'Removing the old sshd service registration (files stay) so the MSI can register its own.'
                Stop-SshdSafe
                $null = Invoke-Exe 'sc.exe' @('delete', 'sshd') 30
                Start-Sleep -Seconds 2
            }
            $ok = Install-ViaWinget
            if (-not $ok) { Info 'winget did not install it. Trying the GitHub MSI.'; $ok = Install-ViaGithubMsi }
        }
        if (-not $ok -and (Test-Path $inboxExe)) { Info "Using the inbox install $inboxExe"; $ok = $true }
        if (-not $ok) { $ok = Install-ViaCapability }
        if (-not $ok) { throw 'OpenSSH Server is not installed. See the messages above.' }
    }
    if (Test-Path $previewExe) { $SshDir = $PreviewDir } else { $SshDir = $InboxDir }
    $SshdExe = Join-Path $SshDir 'sshd.exe'
    $SshExe = Join-Path $SshDir 'ssh.exe'
    $KeygenExe = Join-Path $SshDir 'ssh-keygen.exe'
    $ver = (Invoke-Exe $SshExe @('-V')).All.Trim()
    Info "Using $SshdExe  ($ver)"

    # ---------------------------------------------------------------- 4
    Step 'Make sure the sshd service points to this sshd.exe'
    $svc = Get-SshdService
    if (-not $svc) {
        $inst = Join-Path $SshDir 'install-sshd.ps1'
        if (Test-Path $inst) {
            Info "Registering the service with $inst"
            $r = Invoke-Exe (Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe') @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $inst) 120
            Info $r.All.Trim()
        }
        if (-not (Get-SshdService)) {
            Info 'Creating the sshd service.'
            New-Service -Name sshd -BinaryPathName ('"' + $SshdExe + '"') -DisplayName 'OpenSSH SSH Server' -StartupType Automatic | Out-Null
        }
        $svc = Get-SshdService
    }
    $svcExe = Get-ExeFromPathName $svc.PathName
    if ($svcExe -ne $SshdExe) {
        Info "Service points to $svcExe; changing it to $SshdExe"
        Stop-SshdSafe
        Set-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Services\sshd' -Name ImagePath -Value ('"' + $SshdExe + '"')
    } else { Info "OK: $svcExe" }
    $null = Invoke-Exe 'sc.exe' @('config', 'sshd', 'start=', 'auto') 30
    Info 'Startup type: Automatic'

    # ---------------------------------------------------------------- 5
    Step 'Make sure sshd_config and the ed25519 host key exist'
    $hostKey = Join-Path $SshData 'ssh_host_ed25519_key'
    if (-not (Test-Path $SshdConfig) -or -not (Test-Path $hostKey)) {
        Info 'First start of sshd: it makes C:\ProgramData\ssh, sshd_config and host keys with the correct ACLs.'
        try { Start-SshdSafe } catch { Warn $_.Exception.Message }
        Start-Sleep -Seconds 3
    }
    if (-not (Test-Path $SshdConfig)) {
        $def = Join-Path $SshDir 'sshd_config_default'
        if (-not (Test-Path $def)) { throw "No $SshdConfig and no $def." }
        New-Item -ItemType Directory -Force -Path $SshData | Out-Null
        Copy-Item $def $SshdConfig
        Info "Copied $def"
    }
    if (-not (Test-Path $hostKey)) {
        Info 'Making host keys with ssh-keygen -A'
        $r = Invoke-Exe $KeygenExe @('-A') 60
        Info $r.All.Trim()
    }
    if (-not (Test-Path $hostKey)) { throw "No ed25519 host key at $hostKey." }
    foreach ($f in @($hostKey, $SshdConfig)) {
        $null = Invoke-Exe 'icacls.exe' @($f, '/setowner', "*$SidAdmins")
    }
    Set-StrictAcl $hostKey @($SidSystem, $SidAdmins)
    Info "OK: $hostKey"

    # ---------------------------------------------------------------- 6
    Step 'Find the PQC key exchange algorithms of this OpenSSH'
    $have = (Invoke-Exe $SshExe @('-Q', 'kex')).Out -split "`r?`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ }
    $kex = @($PqcKexWanted | Where-Object { $have -contains $_ })
    Info ('Supported kex: ' + ($have -join ', '))
    if ($kex.Count -eq 0) {
        throw ("This OpenSSH ($ver) has no PQC hybrid key exchange (" + ($PqcKexWanted -join ', ') +
               '). Install Microsoft.OpenSSH.Preview 9.8 or newer (run again without -UseInbox). Classic kex is not used.')
    }
    $haveC = (Invoke-Exe $SshExe @('-Q', 'cipher')).Out -split "`r?`n" | ForEach-Object { $_.Trim() }
    $haveM = (Invoke-Exe $SshExe @('-Q', 'mac')).Out -split "`r?`n" | ForEach-Object { $_.Trim() }
    $ciphers = @($CiphersWanted | Where-Object { $haveC -contains $_ })
    $macs = @($MacsWanted | Where-Object { $haveM -contains $_ })
    if ($ciphers.Count -eq 0 -or $macs.Count -eq 0) { throw 'The strong ciphers or MACs are not available.' }
    Info ('PQC kex to use: ' + ($kex -join ','))

    # ---------------------------------------------------------------- 7
    Step 'Write the managed block in sshd_config and check it with sshd -t'
    $begin = '# BEGIN agent-ssh (managed by enable-agent-ssh.ps1; do not edit)'
    $end = '# END agent-ssh'
    $block = @(
        $begin,
        ('KexAlgorithms ' + ($kex -join ',')),
        ('Ciphers ' + ($ciphers -join ',')),
        ('MACs ' + ($macs -join ',')),
        'HostKey __PROGRAMDATA__/ssh/ssh_host_ed25519_key',
        'PubkeyAuthentication yes',
        'PasswordAuthentication no',
        'PermitEmptyPasswords no',
        $end
    ) -join "`r`n"
    $old = [IO.File]::ReadAllText($SshdConfig)
    $rest = [regex]::Replace($old, '(?s)# BEGIN agent-ssh.*?# END agent-ssh\r?\n?', '')
    $rest = $rest.TrimStart([char]0xFEFF)
    # sshd uses the first value of each keyword, and Match blocks end the global part,
    # so the block goes at the very top.
    $new = $block + "`r`n" + $rest
    if ($new -ne $old) {
        $bak = $SshdConfig + '.bak-agent-ssh-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
        Copy-Item $SshdConfig $bak
        Info "Backup: $bak"
        Write-Ascii $SshdConfig $new
    } else { $bak = ''; Info 'sshd_config already has this block.' }
    $t = Invoke-Exe $SshdExe @('-t') 60
    if ($t.Code -ne 0) {
        if ($bak) { Copy-Item $bak $SshdConfig -Force; Warn "sshd -t failed; restored $bak" }
        throw ('sshd -t failed: ' + $t.All.Trim())
    }
    Info 'sshd -t: OK'

    # ---------------------------------------------------------------- 8
    Step 'Firewall: TCP 22 only from the tailnet'
    Get-NetFirewallRule -Name $FwRuleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -Name $FwRuleName -DisplayName 'OpenSSH (agent-ssh, tailnet only)' -Direction Inbound `
        -Protocol TCP -LocalPort 22 -RemoteAddress @('100.64.0.0/10', 'fd7a:115c:a1e0::/48') -Action Allow -Profile Any | Out-Null
    Info "Rule ${FwRuleName}: TCP 22 from 100.64.0.0/10, fd7a:115c:a1e0::/48"
    $others = Get-NetFirewallRule -Direction Inbound -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -ne $FwRuleName -and $_.Enabled -eq 'True' -and
        ($_.Name -eq 'OpenSSH-Server-In-TCP' -or $_.Name -like '*OpenSSH*' -or $_.DisplayName -like '*OpenSSH*' -or $_.DisplayName -like '*sshd*') }
    foreach ($o in $others) { Disable-NetFirewallRule -Name $o.Name; Info ('Disabled rule: ' + $o.Name + ' (' + $o.DisplayName + ')') }

    # ---------------------------------------------------------------- 9
    Step 'Set the DefaultShell'
    if (-not $Shell) {
        $pw = Join-Path $env:ProgramFiles 'PowerShell\7\pwsh.exe'
        if (Test-Path $pw) { $Shell = $pw } else { $Shell = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe' }
    }
    if (-not (Test-Path $Shell)) { throw "Shell not found: $Shell" }
    if (-not (Test-Path 'HKLM:\SOFTWARE\OpenSSH')) { New-Item -Path 'HKLM:\SOFTWARE\OpenSSH' -Force | Out-Null }
    New-ItemProperty -Path 'HKLM:\SOFTWARE\OpenSSH' -Name DefaultShell -Value $Shell -PropertyType String -Force | Out-Null
    Info "DefaultShell = $Shell"

    # ---------------------------------------------------------------- 10
    Step 'Write the authorized keys'
    function Merge-Keys([string]$Path) {
        $lines = @()
        if (Test-Path $Path) { $lines = @([IO.File]::ReadAllText($Path).TrimStart([char]0xFEFF) -split "`r?`n" | Where-Object { $_.Trim() }) }
        $seen = @{}
        $outL = New-Object System.Collections.Generic.List[string]
        foreach ($l in @($lines + $keys)) {
            $f = $l.Trim() -split '\s+'
            $kid = $l.Trim()
            # Key identity = type + base64 blob (the comment and options can differ).
            for ($i = 0; $i -lt $f.Count - 1; $i++) { if ($f[$i + 1] -match '^AAAA') { $kid = $f[$i] + ' ' + $f[$i + 1]; break } }
            if ($seen.ContainsKey($kid)) { continue }
            $seen[$kid] = $true
            $outL.Add($l.Trim())
        }
        $added = $outL.Count - $lines.Count
        Write-Ascii $Path (($outL -join "`r`n") + "`r`n")
        return $added
    }
    $adminKeys = Join-Path $SshData 'administrators_authorized_keys'
    $n = Merge-Keys $adminKeys
    $null = Invoke-Exe 'icacls.exe' @($adminKeys, '/setowner', "*$SidAdmins")
    Set-StrictAcl $adminKeys @($SidAdmins, $SidSystem)
    Info "$adminKeys : $n new key(s); ACL Administrators + SYSTEM only"
    $userSsh = Join-Path $env:USERPROFILE '.ssh'
    New-Item -ItemType Directory -Force -Path $userSsh | Out-Null
    $userKeys = Join-Path $userSsh 'authorized_keys'
    $n = Merge-Keys $userKeys
    Set-StrictAcl $userKeys @($id.User.Value, $SidSystem, $SidAdmins)
    Info "$userKeys : $n new key(s)"
    $(Invoke-Exe 'icacls.exe' @($adminKeys)).Out -split "`r?`n" | Where-Object { $_.Trim() } | ForEach-Object { Info $_ }

    # ---------------------------------------------------------------- 11
    Step 'Restart sshd (with timeout)'
    Stop-SshdSafe
    Start-SshdSafe
    $null = Invoke-Exe 'sc.exe' @('config', 'sshd', 'start=', 'auto') 30
    Info ('sshd: ' + (Get-Service sshd).Status + ', startup Automatic')

    # ---------------------------------------------------------------- 12
    Step 'Summary'
    $who = (Invoke-Exe 'whoami.exe' @()).Out.Trim()
    $ts = ''
    $tsExe = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
    if (-not (Test-Path $tsExe)) { $c = Get-Command tailscale.exe -ErrorAction SilentlyContinue; if ($c) { $tsExe = $c.Source } else { $tsExe = '' } }
    if ($tsExe) { $ts = ((Invoke-Exe $tsExe @('ip', '-4') 20).Out -split "`r?`n" | Where-Object { $_.Trim() } | Select-Object -First 1) }
    if (-not $ts) { $ts = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -like '100.*' } | Select-Object -First 1).IPAddress }
    if ($ts) { $ts = $ts.Trim() } else { $ts = '<tailscale-ip>' }
    $effKex = ((Invoke-Exe $SshdExe @('-T') 60).Out -split "`r?`n" | Where-Object { $_ -match '^kexalgorithms' }) -join ' '
    $gpu = 'none found'
    $smi = Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue
    if ($smi) { $gpu = ((Invoke-Exe $smi.Source @('--query-gpu=name,memory.total', '--format=csv,noheader') 30).Out.Trim() -split "`r?`n") -join '; ' }
    $user = $env:USERNAME
    Write-Host ''
    Write-Host '================ agent-ssh ready ================' -ForegroundColor Green
    Write-Host "Hostname : $env:COMPUTERNAME"
    Write-Host "whoami   : $who"
    Write-Host "Tailscale: $ts"
    Write-Host "OpenSSH  : $ver  ($SshdExe)"
    Write-Host "Kex      : $effKex"
    Write-Host "Shell    : $Shell"
    Write-Host "GPU      : $gpu"
    Write-Host "Log      : $LogFile"
    Write-Host ''
    Write-Host 'Test from 28palomas (PQC kex only; the second line shows the kex in use):'
    Write-Host ("  ssh -o KexAlgorithms={0} {1}@{2} whoami" -f ($kex -join ','), $user, $ts)
    Write-Host ("  ssh -v -o KexAlgorithms={0} {1}@{2} exit 2>&1 | grep 'kex: algorithm'" -f ($kex -join ','), $user, $ts)
} catch {
    Write-Host ''
    Write-Host ("FAILED at step {0}: {1}" -f $script:StepNo, $_.Exception.Message) -ForegroundColor Red
    Write-Host "Log: $LogFile  (the script is safe to run again)" -ForegroundColor Red
    $exitCode = 1
} finally {
    if ($transcript) { try { Stop-Transcript | Out-Null } catch { } }
}
exit $exitCode
