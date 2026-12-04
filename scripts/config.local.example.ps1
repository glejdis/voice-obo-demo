# Copy this file to config.local.ps1 (same folder; it is not committed) and put your own two test users here.
# config.ps1 loads it after its defaults, so anything you set here wins.
#
# Each user can read the listed containers (Azure RBAC: Storage Blob Data Reader at container scope).
$Cfg.TestUsers = @(
    @{ Upn = 'AmberR@<your-tenant>.onmicrosoft.com'; Containers = @('finance-docs', 'public-docs') },
    @{ Upn = 'BillieV@<your-tenant>.onmicrosoft.com'; Containers = @('hr-docs', 'public-docs') }
)
