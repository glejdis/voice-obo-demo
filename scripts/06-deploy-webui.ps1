# Deploys the web UI to Azure App Service (Linux, Python) and registers its sign-in pages on the client app. Safe to rerun.
# The site holds no secrets: every setting is a public identifier, and users sign in with their own accounts.
. "$PSScriptRoot\config.ps1"

$s = Get-State
foreach ($key in 'tenantId', 'clientAppId', 'serverAppId', 'mcpUrl', 'foundryProjectEndpoint', 'voiceAgentName') {
    if (-not $s[$key]) { throw "Missing '$key' in state. Run the earlier scripts first (01 to 05)." }
}
$rg = $Cfg.ResourceGroup
$plan = $Cfg.WebPlan
$app = $Cfg.WebApp
$python = Join-Path $Root '.venv\Scripts\python.exe'

# --- plan and site ---
az appservice plan show -n $plan -g $rg -o none 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Creating App Service plan $plan (Linux, $($Cfg.WebSku), $($Cfg.WebLocation))" -ForegroundColor Cyan
    az appservice plan create -n $plan -g $rg -l $Cfg.WebLocation --is-linux --sku $Cfg.WebSku --only-show-errors -o none
    if ($LASTEXITCODE -ne 0) { throw 'App Service plan creation failed' }
}
az webapp show -n $app -g $rg -o none 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Creating web app $app (Python 3.12)" -ForegroundColor Cyan
    az webapp create -n $app -g $rg -p $plan --runtime 'PYTHON:3.12' --only-show-errors -o none
    if ($LASTEXITCODE -ne 0) { throw 'web app creation failed' }
}
$siteHost = az webapp show -n $app -g $rg --query defaultHostName -o tsv 2>$null
if (-not $siteHost) { throw 'could not read the web app host name' }

# --- settings: WebSockets for the voice relay, HTTPS only, public identifiers only ---
az webapp config set -n $app -g $rg --web-sockets-enabled true --always-on true --ftps-state Disabled --min-tls-version 1.2 `
    --startup-file 'python -m uvicorn app:app --host 0.0.0.0 --port 8000' --only-show-errors -o none
az webapp update -n $app -g $rg --https-only true --client-affinity-enabled false --only-show-errors -o none
$settings = @(
    'SCM_DO_BUILD_DURING_DEPLOYMENT=true', 'WEBSITES_PORT=8000',
    "TENANT_ID=$($s.tenantId)", "CLIENT_APP_ID=$($s.clientAppId)", "SERVER_APP_ID=$($s.serverAppId)", "MCP_URL=$($s.mcpUrl)",
    "FOUNDRY_PROJECT_ENDPOINT=$($s.foundryProjectEndpoint)", "VOICE_AGENT_NAME=$($s.voiceAgentName)",
    "TEST_USERS=$(@($s.testUsers) -join ',')"
)
az webapp config appsettings set -n $app -g $rg --settings @settings --only-show-errors -o none
if ($LASTEXITCODE -ne 0) { throw 'app settings failed' }

# --- sign-in pages on the client app (single-page-app redirect URIs) ---
& $python (Join-Path $PSScriptRoot 'setup_entra.py') --spa-redirect "https://$siteHost/" --spa-redirect "https://$siteHost/redirect.html" 2>&1 |
    Where-Object { $_ -notmatch 'SyntaxWarning|pattern=' }
if ($LASTEXITCODE -ne 0) { throw 'registering the redirect URIs failed' }

# --- package (the tests stay behind) and deploy ---
$stage = Join-Path $Root '.build-web'
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
New-Item -ItemType Directory -Path $stage | Out-Null
Get-ChildItem (Join-Path $Root 'webui') | Where-Object { $_.Name -notin 'tests', 'pytest.ini', '__pycache__', '.pytest_cache' } |
    ForEach-Object { Copy-Item $_.FullName $stage -Recurse }
Get-ChildItem $stage -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force
$zip = Join-Path $Root '.build-web.zip'
if (Test-Path $zip) { Remove-Item $zip -Force }
[System.IO.Compression.ZipFile]::CreateFromDirectory($stage, $zip)

Write-Host 'Deploying (the first build installs the Python packages and takes a few minutes)...' -ForegroundColor Cyan
# Startup tracking is off: the platform's first container start races the build and is reported as a failure; the health check below is the real test.
az webapp deploy -n $app -g $rg --src-path $zip --type zip --track-status false --timeout 900000 --only-show-errors -o none
if ($LASTEXITCODE -ne 0) { throw 'deployment failed (see: az webapp log deployment show)' }
Remove-Item -Recurse -Force $stage, $zip

Set-State 'webAppName' $app
Set-State 'webAppUrl' "https://$siteHost"

Write-Host "Waiting for https://$siteHost/ to serve this package (the container needs about two minutes to restart) ..." -ForegroundColor Cyan
# The old container keeps answering until the new one replaces it, so a healthy 200 proves nothing: compare the pages with the packaged copies.
$served = [ordered]@{ '/' = 'index.html'; '/static/app.js' = 'app.js'; '/static/style.css' = 'style.css' }
$probe = Join-Path ([IO.Path]::GetTempPath()) 'webui-probe.bin'
for ($i = 0; $i -lt 60; $i++) {
    $current = (curl.exe -s -m 15 -o NUL -w '%{http_code}' "https://$siteHost/healthz") -eq '200'
    foreach ($path in $served.Keys) {
        if (-not $current) { break }
        Remove-Item $probe -Force -ErrorAction SilentlyContinue
        curl.exe -s -m 15 -o $probe "https://$siteHost$path"
        $want = (Get-FileHash (Join-Path $Root "webui\static\$($served[$path])") -Algorithm SHA256).Hash
        $current = (Test-Path $probe) -and ((Get-FileHash $probe -Algorithm SHA256).Hash -eq $want)
    }
    if ($current) { Remove-Item $probe -Force -ErrorAction SilentlyContinue; Write-Host "Ready: https://$siteHost/" -ForegroundColor Green; return }
    Start-Sleep -Seconds 10
}
Remove-Item $probe -Force -ErrorAction SilentlyContinue
throw "the site did not serve the deployed files; check: az webapp log tail -n $app -g $rg"
