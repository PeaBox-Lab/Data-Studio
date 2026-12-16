# Build, sign and package the Windows desktop app as an MSI.
#
#   powershell -ExecutionPolicy Bypass -File scripts\package_msi.ps1
#
# By default this uses a self-signed development certificate (created, trusted
# and exported the first time) and a per-user install, so no administrator
# rights are needed. Pass -PfxPath/-PfxPassword for a real certificate and
# -PerMachine for an all-users install.
#
# Requirements:
#   - WiX Toolset 7 (winget install WiXToolset.WiXCLI); accept its EULA once
#     with: wix eula accept wix7
#   - osslsigncode (winget install MichalTrojnara.osslsigncode)
#
# Result: dist\DataStudio-<version>-windows-x64.msi (signed)

param(
    [switch]$SkipBuild,
    [switch]$SkipSign,
    [switch]$PerMachine,
    [string]$PfxPath,
    [string]$PfxPassword,
    [string]$TimestampUrl = "http://timestamp.digicert.com",
    [string]$Manufacturer = "Data Studio"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

# Fixed per product: changing it turns every upgrade into a side-by-side install.
$upgradeCode = "27583AAF-EF4D-4D5C-9890-964DB33A1595"

# --------------------------------------------------------------------- tools

function Find-Wix {
    $command = Get-Command wix -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    $candidates = Get-ChildItem (Join-Path $env:ProgramFiles "WiX Toolset*") -Directory -ErrorAction SilentlyContinue |
        ForEach-Object { Join-Path $_.FullName "bin\wix.exe" } |
        Where-Object { Test-Path $_ }
    if ($candidates) { return @($candidates)[0] }
    throw "wix.exe not found. Install it with: winget install WiXToolset.WiXCLI"
}

function Find-SignTool {
    $command = Get-Command osslsigncode -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    $packages = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages"
    if (Test-Path $packages) {
        $found = Get-ChildItem $packages -Directory |
            Where-Object { $_.Name -like "*osslsigncode*" } |
            ForEach-Object { Get-ChildItem $_.FullName -Recurse -Filter osslsigncode.exe -ErrorAction SilentlyContinue } |
            Select-Object -First 1
        if ($found) { return $found.FullName }
    }
    throw "osslsigncode not found. Install it with: winget install MichalTrojnara.osslsigncode"
}

$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { $python = "python" }
$wix = Find-Wix
$signTool = Find-SignTool

$version = (& $python -c "from data_studio.version import __version__; print(__version__)").Trim()
$match = [regex]::Match($version, "^(\d+)\.(\d+)\.(\d+)")
if (-not $match.Success) { throw "Cannot turn version '$version' into an MSI version." }
$msiVersion = "$($match.Groups[1].Value).$($match.Groups[2].Value).$($match.Groups[3].Value).0"

$appFolder = Join-Path $root "dist\DataStudio"
$payload = Join-Path $root "build\msi\payload"
$msi = Join-Path $root "dist\DataStudio-$version-windows-x64.msi"

# ------------------------------------------------------------------ signing

$script:pfx = $PfxPath
$script:pfxPassword = $PfxPassword

function Initialize-DevCertificate {
    $folder = Join-Path $root "build\signing"
    New-Item -ItemType Directory -Force $folder | Out-Null
    $script:pfx = Join-Path $folder "datastudio-dev.pfx"
    $passwordFile = Join-Path $folder "password.txt"
    if (Test-Path $script:pfx) {
        if (-not $script:pfxPassword) {
            if (-not (Test-Path $passwordFile)) {
                throw "The development PFX exists but its password is unknown; pass -PfxPassword."
            }
            $script:pfxPassword = (Get-Content $passwordFile -Raw).Trim()
        }
        return
    }

    Write-Host "Creating a self-signed development certificate..."
    $cert = New-SelfSignedCertificate -Type CodeSigningCert `
        -Subject "CN=Data Studio Development" `
        -FriendlyName "Data Studio development signing" `
        -CertStoreLocation Cert:\CurrentUser\My `
        -NotAfter (Get-Date).AddYears(2) `
        -KeyExportPolicy Exportable
    if (-not $script:pfxPassword) {
        $script:pfxPassword = -join (
            (48..57) + (65..90) + (97..122) | Get-Random -Count 24 | ForEach-Object { [char]$_ }
        )
    }
    $secure = ConvertTo-SecureString -String $script:pfxPassword -Force -AsPlainText
    Export-PfxCertificate -Cert $cert -FilePath $script:pfx -Password $secure | Out-Null
    Set-Content -Path $passwordFile -Value $script:pfxPassword -NoNewline

    # Trust it for this user so the signed artifacts verify locally and Windows
    # shows "Data Studio Development" instead of "Unknown publisher".
    $cer = Join-Path $folder "datastudio-dev.cer"
    Export-Certificate -Cert $cert -FilePath $cer | Out-Null
    & certutil.exe -addstore -user Root $cer | Out-Null
    & certutil.exe -addstore -user TrustedPublisher $cer | Out-Null
    Write-Host "Created and trusted certificate $($cert.Thumbprint) (expires $($cert.NotAfter))."
}

function Invoke-Sign([string]$path) {
    if ($SkipSign) {
        Write-Host "Skipping signature: $path"
        return
    }
    $temporary = "$path.signed"
    if (Test-Path $temporary) { Remove-Item $temporary -Force }
    $arguments = @(
        "sign", "-pkcs12", $script:pfx, "-pass", $script:pfxPassword,
        "-h", "sha256", "-n", "Data Studio",
        "-in", $path, "-out", $temporary
    )
    if ($TimestampUrl) { $arguments += @("-t", $TimestampUrl) }
    & $signTool @arguments
    if ($LASTEXITCODE -ne 0) { throw "Signing failed for $path (osslsigncode exit $LASTEXITCODE)." }
    Remove-Item $path -Force
    Move-Item $temporary $path

    $signature = Get-AuthenticodeSignature -FilePath $path
    if ($signature.Status -ne "Valid") {
        throw "Signature check failed for $path`: $($signature.Status) $($signature.StatusMessage)"
    }
    Write-Host "Signed and verified: $path"
}

if ($SkipSign) {
    Write-Host "Skipping signing (-SkipSign)."
} elseif ($PfxPath) {
    $script:pfx = (Resolve-Path $PfxPath).Path
    if (-not $PfxPassword) { throw "-PfxPassword is required together with -PfxPath." }
} else {
    Initialize-DevCertificate
}

# ------------------------------------------------------------------- build

if (-not $SkipBuild) {
    & $python -m PyInstaller scripts\desktop.spec --noconfirm
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE." }
}
$exe = Join-Path $appFolder "DataStudio.exe"
if (-not (Test-Path $exe)) {
    throw "No desktop build at $appFolder. Run without -SkipBuild first."
}

# Work on a copy: a running Data Studio instance locks its own exe in dist.
if (Test-Path $payload) { Remove-Item $payload -Recurse -Force }
New-Item -ItemType Directory -Force (Split-Path $payload) | Out-Null
Copy-Item $appFolder $payload -Recurse
$exe = Join-Path $payload "DataStudio.exe"
Invoke-Sign $exe

# ------------------------------------------------------------- WiX source

function ConvertTo-XmlText([string]$text) {
    return $text.Replace("&", "&amp;").Replace("<", "&lt;").Replace(">", "&gt;").Replace('"', "&quot;")
}

function New-StableGuid([string]$key) {
    $md5 = [System.Security.Cryptography.MD5]::Create()
    try {
        $hash = $md5.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($key))
    } finally {
        $md5.Dispose()
    }
    $bytes = New-Object byte[] 16
    [Array]::Copy($hash, $bytes, 16)
    $bytes[7] = [byte](($bytes[7] -band 0x0F) -bor 0x50)   # version 5
    $bytes[8] = [byte](($bytes[8] -band 0x3F) -bor 0x80)   # RFC 4122 variant
    return ([guid]::new($bytes)).ToString().ToUpper()
}

$script:directoryIds = @{ "" = "INSTALLFOLDER" }
$script:directoryCounter = 0
function Register-Directories([string]$physical, [string]$relative) {
    foreach ($directory in Get-ChildItem -LiteralPath $physical -Directory -Force | Sort-Object Name) {
        $script:directoryCounter++
        $child = if ($relative) { "$relative/$($directory.Name)" } else { $directory.Name }
        $script:directoryIds[$child] = "dir_$($script:directoryCounter)"
        Register-Directories $directory.FullName $child
    }
}
Register-Directories $payload ""

$script:wxs = New-Object System.Text.StringBuilder
function Add-Line([string]$line) { [void]$script:wxs.AppendLine($line) }

function Write-DirectoryTree([string]$physical, [string]$relative, [int]$indent) {
    $pad = " " * $indent
    foreach ($directory in Get-ChildItem -LiteralPath $physical -Directory -Force | Sort-Object Name) {
        $child = if ($relative) { "$relative/$($directory.Name)" } else { $directory.Name }
        Add-Line "$pad<Directory Id=`"$($script:directoryIds[$child])`" Name=`"$(ConvertTo-XmlText $directory.Name)`">"
        Write-DirectoryTree $directory.FullName $child ($indent + 2)
        Add-Line "$pad</Directory>"
    }
}

$script:fileCounter = 0
function Write-Components([string]$physical, [string]$relative) {
    $directoryId = $script:directoryIds[$relative]
    foreach ($file in Get-ChildItem -LiteralPath $physical -File -Force | Sort-Object Name) {
        $script:fileCounter++
        $child = if ($relative) { "$relative/$($file.Name)" } else { $file.Name }
        $guid = New-StableGuid "data-studio-desktop/$($child.ToLowerInvariant())"
        $id = $script:fileCounter
        Add-Line "    <Component Id=`"cmp_$id`" Directory=`"$directoryId`" Guid=`"$guid`">"
        Add-Line "      <File Id=`"fil_$id`" Source=`"$(ConvertTo-XmlText $file.FullName)`" KeyPath=`"yes`" />"
        Add-Line "    </Component>"
    }
    foreach ($directory in Get-ChildItem -LiteralPath $physical -Directory -Force | Sort-Object Name) {
        $child = if ($relative) { "$relative/$($directory.Name)" } else { $directory.Name }
        Write-Components $directory.FullName $child
    }
}

$scope = if ($PerMachine) { "perMachine" } else { "perUser" }
$installRoot = if ($PerMachine) { "ProgramFiles64Folder" } else { "LocalAppDataFolder" }
$menuRoot = if ($PerMachine) { "CommonProgramsFolder" } else { "ProgramMenuFolder" }
$registryRoot = if ($PerMachine) { "HKLM" } else { "HKCU" }
$shortcutGuid = New-StableGuid "data-studio-desktop/start-menu-shortcut"

Add-Line '<Wix xmlns="http://wixtoolset.org/schemas/v4/wxs">'
Add-Line "  <Package Name=`"Data Studio`" Manufacturer=`"$(ConvertTo-XmlText $Manufacturer)`" Version=`"$msiVersion`" UpgradeCode=`"$upgradeCode`" Scope=`"$scope`" Compressed=`"yes`">"
Add-Line '    <MajorUpgrade DowngradeErrorMessage="A newer version of Data Studio is already installed." />'
Add-Line '    <MediaTemplate EmbedCab="yes" />'
Add-Line '    <Property Id="ARPNOMODIFY" Value="1" />'
Add-Line "    <StandardDirectory Id=`"$installRoot`">"
Add-Line '      <Directory Id="INSTALLFOLDER" Name="Data Studio" />'
Add-Line '    </StandardDirectory>'
Add-Line "    <StandardDirectory Id=`"$menuRoot`">"
Add-Line '      <Directory Id="AppMenuFolder" Name="Data Studio" />'
Add-Line '    </StandardDirectory>'
Add-Line '    <Feature Id="Main" Title="Data Studio" Level="1">'
Add-Line '      <ComponentGroupRef Id="AppFiles" />'
Add-Line '      <ComponentRef Id="StartMenuShortcut" />'
Add-Line '    </Feature>'
Add-Line '  </Package>'
Add-Line '  <Fragment>'
Add-Line '    <DirectoryRef Id="INSTALLFOLDER">'
Write-DirectoryTree $payload "" 6
Add-Line '    </DirectoryRef>'
Add-Line '  </Fragment>'
Add-Line '  <Fragment>'
Add-Line '    <ComponentGroup Id="AppFiles">'
Write-Components $payload ""
Add-Line '    </ComponentGroup>'
Add-Line '  </Fragment>'
Add-Line '  <Fragment>'
Add-Line "    <Component Id=`"StartMenuShortcut`" Directory=`"AppMenuFolder`" Guid=`"$shortcutGuid`">"
Add-Line '      <Shortcut Id="AppShortcut" Name="Data Studio" Description="Open Data Studio" Target="[INSTALLFOLDER]DataStudio.exe" WorkingDirectory="INSTALLFOLDER" />'
Add-Line '      <RemoveFolder Id="RemoveAppMenuFolder" Directory="AppMenuFolder" On="uninstall" />'
Add-Line "      <RegistryValue Root=`"$registryRoot`" Key=`"Software\Data Studio`" Name=`"installed`" Type=`"integer`" Value=`"1`" KeyPath=`"yes`" />"
Add-Line '    </Component>'
Add-Line '  </Fragment>'
Add-Line '</Wix>'

$msiFolder = Join-Path $root "build\msi"
New-Item -ItemType Directory -Force $msiFolder | Out-Null
$wxsPath = Join-Path $msiFolder "DataStudio.wxs"
Set-Content -Path $wxsPath -Value $script:wxs.ToString() -Encoding UTF8
Write-Host "WiX source: $wxsPath ($($script:fileCounter) files, $($script:directoryCounter) folders)"

# ---------------------------------------------------------------- package

if (Test-Path $msi) { Remove-Item $msi -Force }
& $wix build -arch x64 -dcl medium -o $msi $wxsPath
if ($LASTEXITCODE -ne 0) {
    Write-Host "If WiX asks for its EULA, accept it once with: wix eula accept wix7"
    throw "WiX failed with exit code $LASTEXITCODE."
}

Invoke-Sign $msi

$size = [math]::Round((Get-Item $msi).Length / 1MB, 1)
Write-Host "MSI: $msi ($size MB)"
exit 0
