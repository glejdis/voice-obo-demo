# Gives each test user read access to their containers only. Plain Azure RBAC at container scope
# (Storage Blob Data Reader). The MCP server itself never holds data access: it always acts as the signed-in user (OBO).
. "$PSScriptRoot\config.ps1"
Assert-TestUsers

$storageId = (Get-State).storageId
if (-not $storageId) { throw 'Run 01-azure-base.ps1 first.' }

foreach ($user in $Cfg.TestUsers) {
    $userId = (Invoke-Az ad user show --id $user.Upn).id
    foreach ($container in $user.Containers) {
        $scope = "$storageId/blobServices/default/containers/$container"
        az role assignment create --assignee-object-id $userId --assignee-principal-type User `
            --role 'Storage Blob Data Reader' --scope $scope --only-show-errors -o none
        if ($LASTEXITCODE -ne 0) { throw "role assignment failed for $($user.Upn) on $container" }
        Write-Host "$($user.Upn) -> Storage Blob Data Reader on '$container'"
    }
}

# The web UI pre-fills these sign-in names.
Set-State 'testUsers' @($Cfg.TestUsers | ForEach-Object { $_.Upn })
