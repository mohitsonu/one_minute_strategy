$ErrorActionPreference = 'Stop'

$repoRoot = (Resolve-Path -LiteralPath (Split-Path -Parent $MyInvocation.MyCommand.Path)).Path
$distRoot = Join-Path $repoRoot 'dist'
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$packageName = "one-minute-options-paper-strategy-$stamp"
$temporaryRoot = [System.IO.Path]::GetTempPath()
$stagingRoot = Join-Path $temporaryRoot $packageName
$zipPath = Join-Path $distRoot "$packageName.zip"

$excludedDirectories = @(
    '.git', '.idea', '.pytest_cache', '.venv', '.vscode',
    '__pycache__', 'dist'
)
$excludedFiles = @(
    '.env', 'shoonya_token.json', 'START_STRATEGY - Shortcut.lnk',
    'One_Minute_CE_PE_Strategy_Guide - Copy.pdf', 'test.txt'
)

$resolvedTemporaryRoot = [System.IO.Path]::GetFullPath($temporaryRoot)
$resolvedStagingRoot = [System.IO.Path]::GetFullPath($stagingRoot)
if (-not $resolvedStagingRoot.StartsWith($resolvedTemporaryRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to use a staging directory outside the system temporary directory: $stagingRoot"
}

New-Item -ItemType Directory -Path $distRoot -Force | Out-Null
New-Item -ItemType Directory -Path $stagingRoot -Force | Out-Null

try {
    $files = Get-ChildItem -LiteralPath $repoRoot -Recurse -Force -File
    foreach ($file in $files) {
        $relative = $file.FullName.Substring($repoRoot.Length).TrimStart(
            [char]'\', [char]'/'
        )
        $parts = $relative -split '[\\/]'
        if ($parts | Where-Object { $_ -in $excludedDirectories }) {
            continue
        }
        if ($parts[0] -eq 'runtime' -and $file.Extension -ne '.csv') {
            continue
        }
        if ($file.Name -in $excludedFiles -or $file.Extension -in @('.pyc', '.log')) {
            continue
        }

        $destination = Join-Path $stagingRoot $relative
        $destinationDirectory = Split-Path -Parent $destination
        New-Item -ItemType Directory -Path $destinationDirectory -Force | Out-Null
        Copy-Item -LiteralPath $file.FullName -Destination $destination
    }

    if (Test-Path -LiteralPath $zipPath) {
        throw "Release archive already exists: $zipPath"
    }
    Compress-Archive -Path (Join-Path $stagingRoot '*') -DestinationPath $zipPath -CompressionLevel Optimal
} finally {
    if (Test-Path -LiteralPath $stagingRoot) {
        Remove-Item -LiteralPath $stagingRoot -Recurse -Force
    }
}

$archive = Get-Item -LiteralPath $zipPath
Write-Host "Created sanitized share package: $($archive.FullName)"
Write-Host "Size: $([math]::Round($archive.Length / 1KB, 1)) KB"
