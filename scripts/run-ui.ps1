# Runs the web UI on this machine at http://localhost:8765 (same sign-in and voice agent as the hosted site).
# Another port needs its sign-in page registered once: python scripts\setup_entra.py --spa-redirect http://localhost:<port>/ --spa-redirect http://localhost:<port>/redirect.html
param([int]$Port = 8765, [switch]$NoBrowser)

$root = Split-Path -Parent $PSScriptRoot
$arguments = @('--port', $Port)
if ($NoBrowser) { $arguments += '--no-browser' }
& (Join-Path $root '.venv\Scripts\python.exe') (Join-Path $root 'webui\app.py') @arguments
