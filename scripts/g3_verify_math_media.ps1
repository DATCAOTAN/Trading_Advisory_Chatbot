#Requires -Version 5.1
# Read-only. Use -MediaRoot only on the mounted research DVD, not the Windows installer.
[CmdletBinding(DefaultParameterSetName = 'Source')]
param(
    [Parameter(Mandatory, ParameterSetName = 'Source')][string]$InputDirectory,
    [Parameter(Mandatory, ParameterSetName = 'Source')][string]$ToolchainDirectory,
    [Parameter(Mandatory, ParameterSetName = 'Media')][string]$MediaRoot,
    [Parameter(Mandatory)][ValidatePattern('^[A-Fa-f0-9]{64}$')][string]$ManifestSha256
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$package = 'a514ef43165603a00061f8419ef90dc6a5ef93f0d44fbd94bd2a85839cb9973e'
$inputs = @('StrategyParity.mq5','ParityDecimal.mqh','s11b_parity.csv','s11b_numeric.csv','numeric_package.json','math.ini')
$helpers = @('g3_math_once.ps1','expected_parity.csv','expected_numeric.csv')
$tools = @('MetaEditor64.exe','terminal64.exe','metatester64.exe')

function Assert-FlatFiles([string]$Directory, [string[]]$Expected) {
    $folder = Get-Item -LiteralPath $Directory -Force
    for ($parent = $folder; $null -ne $parent; $parent = $parent.Parent) {
        if ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'G3_MEDIA_REPARSE_PATH_REFUSED' }
    }
    if (-not $folder.PSIsContainer -or $folder.FullName -notmatch '^[A-Za-z]:\\') { throw 'G3_MEDIA_LOCAL_DIRECTORY_REQUIRED' }
    $actual = @(Get-ChildItem -LiteralPath $folder.FullName -Force)
    if (@($actual | Where-Object { $_.PSIsContainer -or ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) }).Count -or
        $actual.Count -ne $Expected.Count -or
        @($actual | Where-Object { $_.Name -cnotin $Expected }).Count) { throw 'G3_MEDIA_ALLOWLIST_MISMATCH' }
}

function Assert-Pins([string]$Directory, $Pins, [string[]]$Expected) {
    $properties = @($Pins.PSObject.Properties)
    if ($properties.Count -ne $Expected.Count -or @($properties | Where-Object Name -CNotIn $Expected).Count) {
        throw 'G3_MEDIA_MANIFEST_ALLOWLIST_MISMATCH'
    }
    foreach ($property in $properties) {
        $path = Join-Path $Directory $property.Name
        $file = Get-Item -LiteralPath $path -Force
        if ($file -isnot [IO.FileInfo] -or ($file.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
            $property.Value -notmatch '^[a-f0-9]{64}$' -or
            (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ine $property.Value) {
            throw "G3_MEDIA_PIN_MISMATCH: $($property.Name)"
        }
    }
}

if ($PSCmdlet.ParameterSetName -eq 'Media') {
    Assert-FlatFiles $MediaRoot ($inputs + $helpers + $tools + @('manifest.json'))
    $InputDirectory = $ToolchainDirectory = $MediaRoot
} else {
    Assert-FlatFiles $InputDirectory ($inputs + $helpers + @('manifest.json'))
    # The retained toolchain directory may contain old fixture files. Do not copy or read them.
    $vendorDirectory = Get-Item -LiteralPath $ToolchainDirectory -Force
    for ($parent = $vendorDirectory; $null -ne $parent; $parent = $parent.Parent) {
        if ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'G3_MEDIA_REPARSE_PATH_REFUSED' }
    }
    if (-not $vendorDirectory.PSIsContainer -or $vendorDirectory.FullName -notmatch '^[A-Za-z]:\\') {
        throw 'G3_MEDIA_LOCAL_DIRECTORY_REQUIRED'
    }
}
$manifestPath = Join-Path $InputDirectory 'manifest.json'
if ((Get-FileHash -LiteralPath $manifestPath -Algorithm SHA256).Hash -ine $ManifestSha256) {
    throw 'G3_MEDIA_MANIFEST_PIN_MISMATCH'
}
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
if ($manifest.schema -ne 'native-math-static-inputs/v2' -or $manifest.package_sha256 -cne $package -or
    $manifest.files.'numeric_package.json' -cne $package -or $manifest.execution_authorized -ne $false -or
    $manifest.native_invocations -ne 0 -or $manifest.native_status -ne 'NOT_VERIFIED') {
    throw 'G3_MEDIA_WRONG_PACKAGE_OR_AUTHORITY'
}
Assert-Pins $InputDirectory $manifest.files $inputs
Assert-Pins $InputDirectory $manifest.helper_files $helpers
Assert-Pins $ToolchainDirectory $manifest.toolchain_hash_references_only $tools
[pscustomobject]@{ Status = 'PINS_VERIFIED_ONLY'; PackageSha256 = $package
    Files = ($inputs + $helpers + $tools + @('manifest.json')); GuestIsolation = 'NOT_VERIFIED'; NativeAuthorized = $false }
