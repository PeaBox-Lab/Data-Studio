# Build the portable Windows desktop app: PyInstaller one-folder + ZIP.
#
#   powershell -ExecutionPolicy Bypass -File scripts\package_desktop.ps1
#
# Result: dist\DataStudio\DataStudio.exe and dist\DataStudio-<version>-windows-x64.zip
# A signed MSI additionally needs code-signing certificates and WiX/Inno Setup.

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    $python = "python"
}

$version = (& $python -c "from data_studio.version import __version__; print(__version__)").Trim()

& $python -m PyInstaller scripts\desktop.spec --noconfirm
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}

$folder = Join-Path $root "dist\DataStudio"
$zip = Join-Path $root "dist\DataStudio-$version-windows-x64.zip"
if (Test-Path $zip) {
    Remove-Item $zip
}
Compress-Archive -Path $folder -DestinationPath $zip

Write-Host "Portable build: $zip"
exit 0
