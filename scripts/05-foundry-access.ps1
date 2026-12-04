# Records the Foundry project that azd created (the client reads it from .state.json) and lets the test users talk to the
# voice agent: "Foundry Agent Consumer" at the project (runtime use only, no authoring rights).
# What they can READ is still decided only by the document RBAC from 02-user-access.ps1.
. "$PSScriptRoot\config.ps1"
Assert-TestUsers

$env:AZURE_DEV_USER_AGENT = 'microsoft_foundry_skill'
Push-Location (Join-Path $Root 'foundry\docs-voice-agent')
try { $azd = azd env get-values --output json 2>$null | ConvertFrom-Json } finally { Pop-Location }
if (-not $azd.AZURE_AI_PROJECT_ID) {
    throw 'Provision and deploy the voice agent first (in foundry\docs-voice-agent: azd provision, then azd deploy).'
}
Set-State 'foundryAccount' $azd.AZURE_AI_ACCOUNT_NAME
Set-State 'foundryProjectName' $azd.AZURE_AI_PROJECT_NAME
Set-State 'foundryProjectId' $azd.AZURE_AI_PROJECT_ID
Set-State 'foundryProjectEndpoint' $azd.FOUNDRY_PROJECT_ENDPOINT
Set-State 'voiceAgentName' 'docs-voice-agent'

$role = 'Foundry Agent Consumer'

foreach ($user in $Cfg.TestUsers) {
    $userId = (Invoke-Az ad user show --id $user.Upn).id
    az role assignment create --assignee-object-id $userId --assignee-principal-type User `
        --role $role --scope $azd.AZURE_AI_PROJECT_ID --only-show-errors -o none
    if ($LASTEXITCODE -ne 0) { throw "role assignment failed for $($user.Upn)" }
    Write-Host "$($user.Upn) -> $role on the Foundry project"
}
