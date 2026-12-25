$ErrorActionPreference = "Stop"

$root = (git rev-parse --show-toplevel).Trim()
if (-not $root) {
    throw "Not a git repository"
}

$src = Join-Path $root "scripts\hooks\pre-push"
if (-not (Test-Path -LiteralPath $src)) {
    throw "Hook source not found: $src"
}

$gitDir = (git rev-parse --git-dir).Trim()
if (-not [System.IO.Path]::IsPathRooted($gitDir)) {
    $gitDir = Join-Path $root $gitDir
}

$hooksDir = Join-Path $gitDir "hooks"
$dst = Join-Path $hooksDir "pre-push"

if (-not (Test-Path -LiteralPath $hooksDir)) {
    New-Item -ItemType Directory -Path $hooksDir | Out-Null
}

if (Test-Path -LiteralPath $dst) {
    $existing = Get-Content -LiteralPath $dst -Raw -ErrorAction SilentlyContinue
    if ($null -eq $existing) {
        $existing = ""
    }
    if ($existing -notmatch "secret_scan\.py") {
        throw "Refusing to overwrite foreign pre-push hook: $dst"
    }
}

Copy-Item -LiteralPath $src -Destination $dst -Force
Write-Output $dst
