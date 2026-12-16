param(
    [string]$PluginDir = (Join-Path $env:USERPROFILE ".gemini\config\plugins\agy-skill-manager"),
    [string]$DataDir = (Join-Path $env:USERPROFILE ".gemini\antigravity\plugin_data\agy-skill-manager")
)

$ErrorActionPreference = "Stop"

function Resolve-SafeTargetDir {
    param([string]$RawPath)
    if ([string]::IsNullOrWhiteSpace($RawPath)) {
        throw "Refusing to remove empty path."
    }
    $trimmed = $RawPath.Trim()
    if ($trimmed -eq "." -or $trimmed -eq "..") {
        throw "Refusing to remove relative path: '$RawPath'"
    }
    $full = [System.IO.Path]::GetFullPath($trimmed).TrimEnd('\', '/')
    $root = [System.IO.Path]::GetPathRoot($full).TrimEnd('\', '/')
    if (-not $full -or $full -ieq $root) {
        throw "Refusing to remove drive root: '$RawPath'"
    }
    if ($env:USERPROFILE) {
        $homeFull = [System.IO.Path]::GetFullPath($env:USERPROFILE).TrimEnd('\', '/')
        if ($full -ieq $homeFull) {
            throw "Refusing to remove user profile directory: '$RawPath'"
        }
    }
    $cwdFull = [System.IO.Path]::GetFullPath((Get-Location).ProviderPath).TrimEnd('\', '/')
    if ($full -ieq $cwdFull) {
        throw "Refusing to remove current working directory: '$RawPath'"
    }
    return $full
}

$SafePluginDir = Resolve-SafeTargetDir -RawPath $PluginDir
$SafeDataDir = Resolve-SafeTargetDir -RawPath $DataDir

$Removed = @()

if (Test-Path -LiteralPath $SafePluginDir) {
    Remove-Item -LiteralPath $SafePluginDir -Recurse -Force
    $Removed += $SafePluginDir
}

if (Test-Path -LiteralPath $SafeDataDir) {
    Remove-Item -LiteralPath $SafeDataDir -Recurse -Force
    $Removed += $SafeDataDir
}

if ($Removed.Count -eq 0) {
    Write-Host "agy-skill-manager is already clean (no plugin or data directories found)."
} else {
    Write-Host "Cleanly uninstalled agy-skill-manager with zero residue. Removed:"
    $Removed | ForEach-Object { Write-Host "  - $_" }
}
