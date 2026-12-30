$ErrorActionPreference = "Stop"

# Only the owner may read a file with the bot token: mode 600, on Windows an ACL for this user, SYSTEM and
# Administrators. The file is made empty first, so the token is never in a file that others can read.
function Protect-EnvFile([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { [IO.File]::WriteAllText($Path, "") }
    if ($env:OS -eq "Windows_NT") {
        $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        & icacls.exe $Path /inheritance:r /grant:r "*${sid}:F" "*S-1-5-18:F" "*S-1-5-32-544:F" | Out-Null
    }
    else {
        & chmod 600 $Path
    }
    if ($LASTEXITCODE -ne 0) { Write-Warning "Could not limit the access to $Path to its owner" }
}

$envPath = Join-Path $PSScriptRoot ".env"
if (-not (Test-Path -LiteralPath $envPath)) {
    $template = Join-Path $PSScriptRoot "windows.config.local"
    if (-not (Test-Path -LiteralPath $template)) {
        $template = Join-Path $PSScriptRoot "windows.env.example"
    }
    Copy-Item -LiteralPath $template -Destination $envPath
}
$secureToken = Read-Host "Discord bot token" -AsSecureString
$credential = New-Object System.Net.NetworkCredential("", $secureToken)
$token = $credential.Password
if ([string]::IsNullOrWhiteSpace($token)) {
    throw "A bot token is required."
}
$found = $false
[string[]]$lines = @(Get-Content -LiteralPath $envPath)
[string[]]$lines = @($lines | ForEach-Object {
    if ($_ -match "^DISCORD_BOT_TOKEN=") {
        $found = $true
        "DISCORD_BOT_TOKEN=$token"
    }
    else {
        $_
    }
})
if (-not $found) {
    $lines += "DISCORD_BOT_TOKEN=$token"
}
Protect-EnvFile $envPath
[System.IO.File]::WriteAllLines($envPath, $lines, (New-Object System.Text.UTF8Encoding($false)))
$token = $null
$credential = $null
Write-Host "Saved the bot token to $envPath"
