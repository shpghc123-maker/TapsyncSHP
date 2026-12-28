# Build TapsyncSHP: lint, run every check, then the exe (and optionally the installer).
# Stops at the first failure, so a broken build is never produced.
#
#   .\build.ps1                     # dist\TapsyncSHP\TapsyncSHP.exe
#   .\build.ps1 -Installer          # + dist\TapsyncSHP-<version>-Setup.exe (needs Inno Setup 6)
#                                   #   and dist\TapsyncSHP-<version>-portable.zip
#   .\build.ps1 -SkipTests          # only when you know what you are doing
param(
    [string]$DistPath = "dist",
    [switch]$Installer,
    [switch]$SkipTests
)
# Each step is judged by its exit code only: PyInstaller logs to stderr, which Windows
# PowerShell 5.1 would otherwise turn into errors.
$ErrorActionPreference = "Continue"
Set-Location $PSScriptRoot

$py = if (Test-Path ".venv\Scripts\python.exe") { ".venv\Scripts\python.exe" } else { "python" }

function Invoke-Step([string]$Name, [scriptblock]$Block) {
    Write-Host "== $Name" -ForegroundColor Cyan
    & $Block 2>&1 | ForEach-Object { "$_" }
    if ($LASTEXITCODE) { Write-Host "$Name failed (exit code $LASTEXITCODE)" -ForegroundColor Red; exit 1 }
}

Invoke-Step "Lint (ruff)" { & $py -m ruff check . }
if (-not $SkipTests) {
    Invoke-Step "Tests" { & $py tools/run_tests.py }
}
Invoke-Step "PyInstaller" { & $py -m PyInstaller --clean --noconfirm --distpath $DistPath TapsyncSHP.spec }

if ($Installer) {
    $version = (Select-String -Path settings.py -Pattern '^APP_VERSION = "(.+)"').Matches[0].Groups[1].Value
    $iscc = @(
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $iscc) { Write-Host "Inno Setup 6 not found (https://jrsoftware.org/isdl.php)" -ForegroundColor Red; exit 1 }
    Invoke-Step "Installer" { & $iscc "/DAppVersion=$version" "/DSourceDir=$DistPath\TapsyncSHP" installer.iss }
    Write-Host "== Portable zip" -ForegroundColor Cyan
    Compress-Archive -Path "$DistPath\TapsyncSHP\*" -DestinationPath "$DistPath\TapsyncSHP-$version-portable.zip" -Force -ErrorAction Stop
}
Write-Host "Build OK" -ForegroundColor Green
