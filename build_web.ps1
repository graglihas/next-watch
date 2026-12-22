param([string]$Python = "python")

$ErrorActionPreference = "Stop"
Push-Location -LiteralPath $PSScriptRoot
try {
    $buildRoot = Join-Path ([IO.Path]::GetTempPath()) "NextWatchBuild"
    & $Python -m PyInstaller --noconfirm --clean --onefile --windowed --name "Next Watch" --icon "$PSScriptRoot/web/favicon.ico" --add-data "$PSScriptRoot/web:web" --workpath (Join-Path $buildRoot "work") --specpath $buildRoot --distpath $PSScriptRoot (Join-Path $PSScriptRoot "web_app.py")
    if ($LASTEXITCODE -ne 0) { throw "Next Watch packaging failed." }
}
finally {
    Pop-Location
}

