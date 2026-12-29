[CmdletBinding()]
param(
    [string]$Gradle = "gradle",
    [string]$Sdk = $env:ANDROID_HOME,
    [switch]$Offline
)
$ErrorActionPreference = "Stop"

$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..\..")).Path
$project = Join-Path $root "android"
$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Prepare the Music Vault Python environment first."
}
if (-not $Sdk) { throw "Provide -Sdk or ANDROID_HOME for the installed SDK." }
$androidRoot = (Resolve-Path -LiteralPath $Sdk).Path
$signer = Join-Path $androidRoot "build-tools\36.0.0\apksigner.bat"
if (-not (Test-Path -LiteralPath $signer -PathType Leaf)) {
    throw "Android build tools 36.0.0 are required."
}
$runner = (Get-Command $Gradle -CommandType Application -ErrorAction Stop).Source
$oldSdk = $env:ANDROID_HOME
$oldRoot = $env:ANDROID_SDK_ROOT
$oldInterop = $env:MV_ANDROID_INTEROP
Push-Location $project
try {
    $env:ANDROID_HOME = $androidRoot
    $env:ANDROID_SDK_ROOT = $androidRoot
    $env:MV_ANDROID_INTEROP = $python
    $arguments = @("--no-daemon", "--console=plain")
    if ($Offline) { $arguments += "--offline" }
    $arguments += @("testPreviewUnitTest", "lintPreview", "assemblePreview")
    & $runner @arguments
    if ($LASTEXITCODE -ne 0) { throw "Android test, lint or build failed." }

    $report = Join-Path $project "build\test-results\testPreviewUnitTest\TEST-com.jcjohnson9.musicvault.InteropTest.xml"
    [xml]$tests = Get-Content -Raw -LiteralPath $report
    if ([int]$tests.testsuite.skipped -ne 0 -or [int]$tests.testsuite.tests -lt 3) {
        throw "The synthetic QR transfer must run before using this build."
    }
    $apk = Join-Path $project "build\outputs\apk\preview\MusicVault-preview.apk"
    & $signer verify --verbose $apk
    if ($LASTEXITCODE -ne 0) { throw "Android package signature did not verify." }
    Write-Host "Local Android preview (debug signed, not for distribution): $apk"
    Write-Host "SHA-256:" (Get-FileHash -Algorithm SHA256 -LiteralPath $apk).Hash
}
finally {
    $env:MV_ANDROID_INTEROP = $oldInterop
    $env:ANDROID_HOME = $oldSdk
    $env:ANDROID_SDK_ROOT = $oldRoot
    Pop-Location
}
