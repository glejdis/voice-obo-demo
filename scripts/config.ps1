# Shared configuration for the voice OBO demo scripts. Dot-source it: . "$PSScriptRoot\config.ps1"
$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent $PSScriptRoot
$StateFile = Join-Path $Root '.state.json'

$account = az account show -o json 2>$null | ConvertFrom-Json
if (-not $account) { throw 'Not signed in to Azure CLI. Run: az login' }

$Cfg = [ordered]@{
    SubscriptionId = $account.id
    TenantId       = $account.tenantId
    Location       = 'swedencentral'
    ResourceGroup  = 'rg-voice-obo-demo'
    Containers     = @('finance-docs', 'hr-docs', 'public-docs')
    # Who can read which container (Azure RBAC: Storage Blob Data Reader at container scope).
    # Placeholders: put your own two users in scripts\config.local.ps1 (not committed), see config.local.example.ps1.
    TestUsers      = @(
        @{ Upn = 'AmberR@<your-tenant>.onmicrosoft.com'; Containers = @('finance-docs', 'public-docs') },
        @{ Upn = 'BillieV@<your-tenant>.onmicrosoft.com'; Containers = @('hr-docs', 'public-docs') }
    )
    Identity       = 'id-docs-mcp'
    AcaEnv         = 'cae-voice-obo-demo'
    AcaApp         = 'ca-docs-mcp'
    ServerAppName  = 'voice-obo-docs-mcp-server'
    ClientAppName  = 'voice-obo-test-client'
    Scope          = 'Documents.Read'
}

# Deterministic suffix so reruns reuse the same globally unique names.
$sha = [Security.Cryptography.SHA1]::Create()
$bytes = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes("$($Cfg.SubscriptionId)/$($Cfg.ResourceGroup)"))
$suffix = ([BitConverter]::ToString($bytes).Replace('-', '').ToLower()).Substring(0, 5)
$Cfg.Storage = "stvoiceobo$suffix"
$Cfg.Acr = "acrvoiceobo$suffix"
$Cfg.WebPlan = 'asp-voice-obo-ui'
$Cfg.WebApp = "app-voice-obo-$suffix"
$Cfg.WebSku = 'B1'
$Cfg.WebLocation = 'westeurope'  # Linux B1 had no capacity in swedencentral; only the web tier lives here

# Your own settings (your two test users, or anything else to override) go in config.local.ps1 next to this file.
# It is not committed: copy config.local.example.ps1 to start.
$localConfig = Join-Path $PSScriptRoot 'config.local.ps1'
if (Test-Path -LiteralPath $localConfig) { . $localConfig }

function Assert-TestUsers {
    if (@($Cfg.TestUsers | Where-Object { $_.Upn -match '[<>]' }).Count -gt 0) {
        throw 'Set your two test users first: copy scripts\config.local.example.ps1 to scripts\config.local.ps1 and edit the sign-in names.'
    }
}

function Get-State {
    if (Test-Path -LiteralPath $StateFile) { Get-Content -LiteralPath $StateFile -Raw | ConvertFrom-Json -AsHashtable } else { @{} }
}

function Set-State([string]$Key, $Value) {
    $state = Get-State
    $state[$Key] = $Value
    $state | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $StateFile -Encoding UTF8
}

function Invoke-Az {
    # Runs az and returns parsed JSON; stops on failure (stderr noise from extensions is ignored).
    $out = & az @args --only-show-errors -o json 2>$null
    if ($LASTEXITCODE -ne 0) { throw "az $($args -join ' ') failed (exit $LASTEXITCODE)" }
    if ($out) { $out | ConvertFrom-Json }
}
