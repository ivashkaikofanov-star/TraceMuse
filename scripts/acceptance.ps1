param(
    [string]$OutputDirectory,
    [string[]]$Presentation = @(),
    [string]$Blind,
    [string]$Reference,
    [switch]$GlobalOnly,
    [string]$MvpControls,
    [string[]]$MvpImages = @()
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root 'backend\.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'TraceMuse Python environment is missing. See README.md.'
}
$pptx = Join-Path $root 'backend\.venv\Lib\site-packages\pptx\__init__.py'
if (-not $GlobalOnly -and -not $MvpControls -and -not (Test-Path -LiteralPath $pptx)) {
    & $python -m pip install --disable-pip-version-check 'python-pptx>=1.0.2,<2'
    if ($LASTEXITCODE -ne 0) { throw 'Could not install the PPTX fixture generator.' }
}
$arguments = @('-m', 'app.acceptance')
if ($OutputDirectory) {
    $arguments += @('--output', $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory))
}
foreach ($file in $Presentation) {
    $arguments += @('--presentation', (Resolve-Path -LiteralPath $file).Path)
}
if ($Blind) { $arguments += @('--blind', (Resolve-Path -LiteralPath $Blind).Path) }
if ($Reference) { $arguments += @('--reference', (Resolve-Path -LiteralPath $Reference).Path) }
if ($GlobalOnly) { $arguments += '--global-only' }
if ($MvpControls) { $arguments += @('--mvp-controls', (Resolve-Path -LiteralPath $MvpControls).Path) }
if ($MvpImages.Count) { $arguments += '--mvp-images'; $arguments += $MvpImages }
Push-Location (Join-Path $root 'backend')
try {
    & $python @arguments
    $result = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $result
