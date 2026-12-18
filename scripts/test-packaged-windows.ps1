# Run on a disposable Windows Actions runner after building the shipping NSIS installer.
$ErrorActionPreference = 'Stop'
if ($env:RUNNER_OS -ne 'Windows') { throw 'This gate requires a Windows Actions runner.' }
$repo = Split-Path -Parent $PSScriptRoot
$desktop = Join-Path $repo 'electron'
$installers = @(Get-ChildItem (Join-Path $desktop 'dist/*.exe') -File)
if ($installers.Count -ne 1) { throw "Expected one NSIS installer, found $($installers.Count)." }
$installer = $installers[0]
$installDir = Join-Path $env:RUNNER_TEMP ("stellaris-installed-" + [guid]::NewGuid())
$proof = Join-Path $desktop 'packaged-windows-proof'
New-Item -ItemType Directory -Force $proof | Out-Null
$install = Start-Process -FilePath $installer.FullName -ArgumentList @('/S', '/currentuser', "/D=$installDir") -Wait -PassThru
if ($install.ExitCode -ne 0) { throw "Installer failed with exit code $($install.ExitCode)." }
$executable = Join-Path $installDir 'Stellaris Companion.exe'
foreach ($file in @($executable, (Join-Path $installDir 'resources/app.asar'), (Join-Path $installDir 'resources/python-backend/stellaris-backend.exe'))) {
  if (!(Test-Path $file -PathType Leaf)) { throw "Installed resource missing: $file" }
}
@{ installer = $installer.Name; sha256 = (Get-FileHash $installer.FullName -Algorithm SHA256).Hash;
   executable = $executable; installedAt = (Get-Date).ToUniversalTime().ToString('o') } |
  ConvertTo-Json | Set-Content (Join-Path $proof 'installer.json')
# A POSIX-style PYTHON_BIN from the build shell cannot be spawned by Windows Node.
$env:PYTHON_BIN = (Get-Command python.exe).Source
$env:E2E_EXECUTABLE_PATH = $executable
$env:E2E_SHOW_WINDOWS = '1'
$env:PLAYWRIGHT_JSON_OUTPUT_NAME = Join-Path $proof 'results.json'
& python (Join-Path $repo 'scripts/qa/packaged_chatgpt_smoke.py') `
  --backend (Join-Path $installDir 'resources/python-backend/stellaris-backend.exe') `
  --parser (Join-Path $installDir 'resources/rust-parser/stellaris-parser.exe') `
  --output (Join-Path $proof 'chatgpt-bridge')
if ($LASTEXITCODE -ne 0) { throw "Installed ChatGPT bridge smoke failed with exit code $LASTEXITCODE." }
Push-Location $desktop
try {
  & node node_modules/@playwright/test/cli.js test e2e/announcements.spec.js e2e/packaged-windows.spec.js e2e/packaged-advisor.spec.js e2e/response-completeness.spec.js e2e/feedback-capture.spec.js --reporter=list,json
  if ($LASTEXITCODE -ne 0) { throw "Installed Windows journeys failed with exit code $LASTEXITCODE." }
  $results = Get-Content $env:PLAYWRIGHT_JSON_OUTPUT_NAME -Raw | ConvertFrom-Json
  if ($null -eq $results.stats -or $results.stats.expected -lt 1 -or $results.stats.skipped -ne 0 -or $results.stats.unexpected -ne 0 -or $results.stats.flaky -ne 0) {
    throw 'Every installed Windows journey must pass without skips or flaky retries.'
  }
} finally {
  Pop-Location
  Remove-Item Env:E2E_EXECUTABLE_PATH -ErrorAction SilentlyContinue
}
