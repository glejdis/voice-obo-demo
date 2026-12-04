# Creates the Azure resources the demo needs. Safe to rerun.
#
# Tenant governance policy forces storage accounts to publicNetworkAccess=Disabled, so the documents are only
# reachable through a private endpoint. The Container Apps environment therefore lives in a VNet that has that
# private endpoint (and the private DNS zone) - the MCP server reaches Blob storage only from inside the VNet.
. "$PSScriptRoot\config.ps1"

$rg = $Cfg.ResourceGroup
$loc = $Cfg.Location
$vnet = 'vnet-voice-obo'
$acaSubnet = 'snet-aca'
$peSubnet = 'snet-pe'
$dnsZone = 'privatelink.blob.core.windows.net'
$workspace = 'log-voice-obo-demo'

function Step([string]$text) { Write-Host $text -ForegroundColor Cyan }
function Check([string]$what) { if ($LASTEXITCODE -ne 0) { throw "$what failed" } }

Write-Host "Subscription $($account.name) | tenant $($Cfg.TenantId) | $loc"
az extension add --name containerapp --only-show-errors 2>$null | Out-Null

Step '1/8 Resource group'
az group create -n $rg -l $loc --tags purpose=voice-obo-demo --only-show-errors -o none; Check 'resource group'

Step '2/8 Log Analytics workspace'
az monitor log-analytics workspace create -g $rg -n $workspace -l $loc --only-show-errors -o none; Check 'log analytics'

Step '3/8 Virtual network, subnets and private DNS zone'
# Create-if-missing: re-running 'vnet create' would try to remove the in-use private endpoint subnet.
az network vnet show -n $vnet -g $rg -o none 2>$null
if ($LASTEXITCODE -ne 0) {
    az network vnet create -n $vnet -g $rg -l $loc --address-prefixes 10.20.0.0/16 --only-show-errors -o none; Check 'vnet'
}
az network vnet subnet show -n $acaSubnet --vnet-name $vnet -g $rg -o none 2>$null
if ($LASTEXITCODE -ne 0) {
    az network vnet subnet create -n $acaSubnet --vnet-name $vnet -g $rg --address-prefixes 10.20.0.0/26 `
        --delegations Microsoft.App/environments --only-show-errors -o none; Check 'aca subnet'
}
az network vnet subnet show -n $peSubnet --vnet-name $vnet -g $rg -o none 2>$null
if ($LASTEXITCODE -ne 0) {
    az network vnet subnet create -n $peSubnet --vnet-name $vnet -g $rg --address-prefixes 10.20.1.0/27 --only-show-errors -o none; Check 'private endpoint subnet'
}
az network private-dns zone show -g $rg -n $dnsZone -o none 2>$null
if ($LASTEXITCODE -ne 0) { az network private-dns zone create -g $rg -n $dnsZone --only-show-errors -o none; Check 'private dns zone' }
az network private-dns link vnet show -g $rg -z $dnsZone -n "link-$vnet" -o none 2>$null
if ($LASTEXITCODE -ne 0) { az network private-dns link vnet create -g $rg -n "link-$vnet" -z $dnsZone -v $vnet -e false --only-show-errors -o none; Check 'private dns link' }

Step '4/8 Storage account (Azure AD auth only, public network access disabled) and containers'
az storage account create -n $Cfg.Storage -g $rg -l $loc --sku Standard_LRS --kind StorageV2 `
    --allow-blob-public-access false --allow-shared-key-access false --min-tls-version TLS1_2 `
    --public-network-access Disabled --only-show-errors -o none; Check 'storage account'
$storage = Invoke-Az storage account show -n $Cfg.Storage -g $rg
foreach ($container in $Cfg.Containers) {
    # Containers are created through ARM (control plane), which works without data-plane network access.
    az storage container-rm create --storage-account $Cfg.Storage -g $rg -n $container --only-show-errors -o none; Check "container $container"
}

Step '5/8 Private endpoint for Blob storage'
az network private-endpoint create -g $rg -n "pe-$($Cfg.Storage)" -l $loc --vnet-name $vnet --subnet $peSubnet `
    --private-connection-resource-id $storage.id --group-id blob --connection-name pe-conn-blob --only-show-errors -o none; Check 'private endpoint'
az network private-endpoint dns-zone-group create -g $rg --endpoint-name "pe-$($Cfg.Storage)" -n default `
    --private-dns-zone $dnsZone --zone-name blob --only-show-errors -o none; Check 'dns zone group'

Step '6/8 Managed identity (credential for the MCP server app registration)'
az identity create -n $Cfg.Identity -g $rg -l $loc --only-show-errors -o none; Check 'managed identity'
$identity = Invoke-Az identity show -n $Cfg.Identity -g $rg

Step '7/8 Container registry'
az acr create -n $Cfg.Acr -g $rg -l $loc --sku Basic --only-show-errors -o none; Check 'acr'
$acr = Invoke-Az acr show -n $Cfg.Acr -g $rg
az role assignment create --assignee-object-id $identity.principalId --assignee-principal-type ServicePrincipal `
    --role AcrPull --scope $acr.id --only-show-errors -o none; Check 'AcrPull assignment'

Step '8/8 Container Apps environment inside the VNet'
$subnetId = (Invoke-Az network vnet subnet show -n $acaSubnet --vnet-name $vnet -g $rg).id
$existing = az containerapp env show -n $Cfg.AcaEnv -g $rg -o json 2>$null | ConvertFrom-Json
if ($existing -and -not $existing.properties.vnetConfiguration.infrastructureSubnetId) {
    Write-Host '  existing environment has no VNet; recreating it inside the VNet'
    az containerapp env delete -n $Cfg.AcaEnv -g $rg --yes --only-show-errors -o none; Check 'environment delete'
    $existing = $null
}
if (-not $existing) {
    $workspaceId = az monitor log-analytics workspace show -g $rg -n $workspace --query customerId -o tsv
    $workspaceKey = az monitor log-analytics workspace get-shared-keys -g $rg -n $workspace --query primarySharedKey -o tsv
    az containerapp env create -n $Cfg.AcaEnv -g $rg -l $loc --infrastructure-subnet-resource-id $subnetId `
        --logs-workspace-id $workspaceId --logs-workspace-key $workspaceKey --only-show-errors -o none; Check 'container apps environment'
}

Set-State 'subscriptionId' $Cfg.SubscriptionId
Set-State 'tenantId' $Cfg.TenantId
Set-State 'resourceGroup' $rg
Set-State 'location' $loc
Set-State 'storageAccount' $Cfg.Storage
Set-State 'storageId' $storage.id
Set-State 'acrName' $Cfg.Acr
Set-State 'acrLoginServer' $acr.loginServer
Set-State 'identityId' $identity.id
Set-State 'identityClientId' $identity.clientId
Set-State 'identityPrincipalId' $identity.principalId
Write-Host "Done. State saved to $StateFile"
