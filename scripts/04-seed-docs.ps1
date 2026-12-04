# Seeds the demo documents from inside the VNet (storage only has a private endpoint) with a one-shot Container Apps job.
# The managed identity gets Blob Data Contributor ONLY for the duration of the job and loses it again afterwards.
. "$PSScriptRoot\config.ps1"

$s = Get-State
if (-not $s.image) { throw 'Run 03-deploy-mcp.ps1 first (it builds the image that contains the documents).' }
$rg = $Cfg.ResourceGroup
$job = 'job-seed-docs'
$role = 'Storage Blob Data Contributor'

try {
    Write-Host "Granting '$role' to the managed identity (temporary)" -ForegroundColor Cyan
    az role assignment create --assignee-object-id $s.identityPrincipalId --assignee-principal-type ServicePrincipal `
        --role $role --scope $s.storageId --only-show-errors -o none
    if ($LASTEXITCODE -ne 0) { throw 'temporary role assignment failed' }

    $envVars = @("STORAGE_ACCOUNT=$($Cfg.Storage)", "MANAGED_IDENTITY_CLIENT_ID=$($s.identityClientId)")
    az containerapp job show -n $job -g $rg -o none 2>$null
    if ($LASTEXITCODE -ne 0) {
        az containerapp job create -n $job -g $rg --environment $Cfg.AcaEnv --trigger-type Manual --replica-timeout 900 `
            --replica-retry-limit 0 --replica-completion-count 1 --parallelism 1 --image $s.image `
            --registry-server $s.acrLoginServer --registry-identity $s.identityId --mi-user-assigned $s.identityId `
            --cpu 0.25 --memory 0.5Gi --command python --args seed.py --env-vars @envVars --only-show-errors -o none
    } else {
        az containerapp job update -n $job -g $rg --image $s.image --set-env-vars @envVars --only-show-errors -o none
    }
    if ($LASTEXITCODE -ne 0) { throw 'job create/update failed' }

    Write-Host 'Starting the seed job...' -ForegroundColor Cyan
    $execution = az containerapp job start -n $job -g $rg --query name -o tsv 2>$null
    if (-not $execution) { throw 'job start failed' }

    $status = ''
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Seconds 10
        $status = az containerapp job execution show -n $job -g $rg --job-execution-name $execution --query properties.status -o tsv 2>$null
        Write-Host "  $execution : $status"
        if ($status -in 'Succeeded', 'Failed', 'Stopped', 'Degraded') { break }
    }

    Write-Host '--- job log ---'
    $logs = az containerapp job logs show -n $job -g $rg --execution $execution --container $job --format text --only-show-errors 2>$null
    $logs | Select-Object -Last 15
    if ($status -ne 'Succeeded') { throw "seed job ended with status '$status'" }
}
finally {
    az role assignment delete --assignee $s.identityPrincipalId --role $role --scope $s.storageId --only-show-errors 2>$null
    Write-Host "Removed the temporary '$role' role from the managed identity."
}
