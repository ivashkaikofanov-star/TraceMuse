param(
    [int]$AuditId = 24,
    [switch]$Live,
    [switch]$AiSearch,
    [switch]$CommonsControl,
    [string]$Presentation,
    [string]$Reference,
    [string]$Pdf,
    [string]$OutputFile = 'tracemuse-diagnostics.json'
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root 'backend\.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Python backend environment is missing. Use the installation commands in README.md.'
}
$argsForPython = @('-m', 'app.diagnostics', '--audit-id', $AuditId)
if ($Live) { $argsForPython += '--live' }
if ($AiSearch) { $argsForPython += '--ai-search' }
if ($CommonsControl) { $argsForPython += '--commons-control' }
if ($Presentation) { $argsForPython += @('--presentation', $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Presentation)) }
if ($Reference) { $argsForPython += @('--reference', $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Reference)) }
if ($Pdf) { $argsForPython += @('--pdf', $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Pdf)) }
$outputPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputFile)
Push-Location (Join-Path $root 'backend')
try {
    $report = & $python @argsForPython
    if ($LASTEXITCODE -ne 0) { throw "TraceMuse diagnostics exited with code $LASTEXITCODE." }
    $report | Set-Content -LiteralPath $outputPath -Encoding UTF8
    Write-Output $outputPath
}
finally { Pop-Location }
