# Optional artwork regeneration only. See docs/LISTENING_WORKSPACE.md.
$ErrorActionPreference = "Stop"
& node (Join-Path $PSScriptRoot "export_windows_icon.cjs")
if ($LASTEXITCODE -ne 0) { throw "Icon export failed. Check Node and sharp." }
