# Gera o executável único PortalAsfaltoSaneago.exe em dist\
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$py = ".\.venv\Scripts\python.exe"
$pyinstaller = ".\.venv\Scripts\pyinstaller.exe"

# Se existir credentials\sheets_key.json, embute no módulo src\sheets_cred_embedded.py
$credJson = ".\credentials\sheets_key.json"
$embeddedPy = ".\src\sheets_cred_embedded.py"
if (Test-Path $credJson) {
    Write-Host "Embutindo credencial Google Sheets no executavel..."
    & $py -c "import json; d=json.load(open(r'$credJson', encoding='utf-8')); open(r'$embeddedPy','w',encoding='utf-8').write('EMBEDDED_SA_KEY = ' + repr(d) + '\n')"
}

& $pyinstaller `
    --noconfirm `
    --onefile `
    --name "PortalAsfaltoSaneago" `
    --add-data "ui\index.html;ui" `
    main.py

if (Test-Path $embeddedPy) {
    Remove-Item $embeddedPy -Force
}

Write-Host "`nExecutavel gerado em: $PSScriptRoot\dist\PortalAsfaltoSaneago.exe"
