# Windows PowerShell 5.1+. This script only changes process environment variables.
# No HTTP requests, files, user profile edits or delivery calls.
[CmdletBinding()]
param([switch]$Clear)

$ErrorActionPreference = 'Stop'

function Clear-PremarketSessionValues {
    Remove-Item -LiteralPath @('Env:DATABASE_URL', 'Env:LINE_CHANNEL_ACCESS_TOKEN', 'Env:LINE_TARGET_ID') -ErrorAction SilentlyContinue
}

function Read-PremarketPrivateValue([string]$Prompt) {
    $secureValue = Read-Host -Prompt $Prompt -AsSecureString
    try {
        $value = [System.Net.NetworkCredential]::new('', $secureValue).Password.Trim()
        if ([string]::IsNullOrWhiteSpace($value)) {
            throw 'Required value is empty.'
        }
        return $value
    }
    finally {
        $secureValue.Dispose()
    }
}

if ($Clear) {
    Clear-PremarketSessionValues
    Write-Host 'Cleared the three premarket values in this PowerShell process.'
    return
}

try {
    $url = Read-PremarketPrivateValue 'DATABASE_URL (same Cloud SQL database as premarket-shadow)'
    $token = Read-PremarketPrivateValue 'LINE_CHANNEL_ACCESS_TOKEN'
    $userId = Read-PremarketPrivateValue 'LINE_TARGET_ID (your own U... ID)'
    if ($userId -cnotmatch '^U[0-9A-Fa-f]{32}$') {
        throw 'Expected a single LINE user ID (U and 32 hex characters).'
    }
    $env:DATABASE_URL = $url
    $env:LINE_CHANNEL_ACCESS_TOKEN = $token
    $env:LINE_TARGET_ID = $userId
    Write-Host 'Values set for this PowerShell process. No message has been sent.'
}
catch {
    Clear-PremarketSessionValues
    throw
}
finally {
    Remove-Variable -Name @('url', 'token', 'userId') -ErrorAction SilentlyContinue
}
