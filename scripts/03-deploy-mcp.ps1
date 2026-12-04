# Builds the MCP server image in ACR (no local Docker needed) and creates / updates the container app. Safe to rerun.
. "$PSScriptRoot\config.ps1"

$s = Get-State
foreach ($key in 'acrName', 'acrLoginServer', 'identityId', 'identityClientId', 'serverAppId') {
    if (-not $s[$key]) { throw "Missing '$key' in state. Run 01-azure-base.ps1 and setup_entra.py first." }
}
$rg = $Cfg.ResourceGroup
$tag = Get-Date -Format 'yyyyMMddHHmmss'
$image = "$($s.acrLoginServer)/docs-mcp:$tag"

# --- stage a clean build context (no venv, tests or state files) ---
$stage = Join-Path $Root '.build'
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
New-Item -ItemType Directory -Path $stage | Out-Null
Copy-Item -Recurse (Join-Path $Root 'mcp-server\app') (Join-Path $stage 'app')
Copy-Item (Join-Path $Root 'mcp-server\seed.py'), (Join-Path $Root 'mcp-server\Dockerfile'), (Join-Path $Root 'mcp-server\requirements.txt') $stage
Copy-Item -Recurse (Join-Path $Root 'docs-sample') (Join-Path $stage 'docs-sample')
Get-ChildItem $stage -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force

Write-Host "Building $image in ACR (cloud build)..." -ForegroundColor Cyan
# Logs are not streamed: the az CLI crashes on Windows consoles (cp1252) when the build output has non-ASCII characters.
$env:PYTHONUTF8 = '1'
$run = az acr build -r $s.acrName -t "docs-mcp:$tag" $stage --no-logs --only-show-errors -o json 2>$null | ConvertFrom-Json
if (-not $run) { throw 'acr build could not be queued' }
if ($run.status -ne 'Succeeded') {
    az acr task logs -r $s.acrName --run-id $run.runId 2>&1 | Select-Object -Last 40
    throw "acr build failed (run $($run.runId), status $($run.status))"
}
Write-Host "Build $($run.runId) succeeded." -ForegroundColor Green
Remove-Item -Recurse -Force $stage

# --- container app ---
$domain = az containerapp env show -n $Cfg.AcaEnv -g $rg --query properties.defaultDomain -o tsv 2>$null
$fqdn = "$($Cfg.AcaApp).$domain"
$envVars = @(
    "TENANT_ID=$($Cfg.TenantId)", "SERVER_APP_ID=$($s.serverAppId)", "STORAGE_ACCOUNT=$($Cfg.Storage)",
    "MANAGED_IDENTITY_CLIENT_ID=$($s.identityClientId)", "PUBLIC_HOST=$fqdn", "DOCS_CONTAINERS=$($Cfg.Containers -join ',')"
)

az containerapp show -n $Cfg.AcaApp -g $rg -o none 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Creating container app $($Cfg.AcaApp) ($fqdn)" -ForegroundColor Cyan
    az containerapp create -n $Cfg.AcaApp -g $rg --environment $Cfg.AcaEnv --image $image `
        --registry-server $s.acrLoginServer --registry-identity $s.identityId --user-assigned $s.identityId `
        --ingress external --target-port 8080 --transport auto --min-replicas 1 --max-replicas 2 --cpu 0.5 --memory 1Gi `
        --env-vars @envVars --only-show-errors -o none
} else {
    Write-Host "Updating container app $($Cfg.AcaApp)" -ForegroundColor Cyan
    az containerapp update -n $Cfg.AcaApp -g $rg --image $image --set-env-vars @envVars --only-show-errors -o none
}
if ($LASTEXITCODE -ne 0) { throw 'container app create/update failed' }

Set-State 'image' $image
Set-State 'mcpFqdn' $fqdn
Set-State 'mcpUrl' "https://$fqdn/mcp"
Write-Host "MCP endpoint: https://$fqdn/mcp"
