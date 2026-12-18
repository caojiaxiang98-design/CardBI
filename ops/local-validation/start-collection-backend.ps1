param(
    [ValidateRange(1, 65535)]
    [int]$Port = 8092
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$python = Join-Path $root '.venv/Scripts/python.exe'
if (!(Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'CardBI Python environment is missing.'
}

$required = @('CARDBI_COLLECTION_DATABASE_URL', 'CARDBI_SCOPED_INGESTION_DSN')
foreach ($name in $required) {
    if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($name))) {
        throw "Missing backend setting $name"
    }
}

Push-Location -LiteralPath $root
try {
    & $python -m uvicorn cardbi.collection.app:create_app --factory --host 127.0.0.1 --port $Port
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
