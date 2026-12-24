# Build with the active, locked Python 3.14 Windows environment from the repository root.
$ErrorActionPreference = "Stop"
$project = Split-Path $PSScriptRoot -Parent
Push-Location $project
try {
    python -m PyInstaller --clean --noconfirm --onedir --windowed --name ClinicDesktop `
        --specpath build --paths src --collect-submodules clinic_management.desktop.panels `
        --collect-data tzdata --add-data "$project/.env.example;." `
        --exclude-module psycopg --exclude-module clinic_management.infrastructure `
        --exclude-module clinic_management.config.server --exclude-module pytest `
        src/clinic_management/bootstrap/desktop.py
    if ($LASTEXITCODE) { throw "Desktop packaging failed" }
    $unsafe = Get-ChildItem -Recurse -File dist/ClinicDesktop | Where-Object {
        $_.Name -match '(^\.env$|\.clixml$|\.key$|\.log$|\.pfx$|\.p12$|^clinic-development\.env$)'
    }
    if ($unsafe) { throw "Unexpected private artifact in desktop directory" }
    Compress-Archive -LiteralPath dist/ClinicDesktop -DestinationPath dist/ClinicDesktop.zip -Force
    Get-FileHash -Algorithm SHA256 dist/ClinicDesktop.zip
} finally {
    Pop-Location
}
