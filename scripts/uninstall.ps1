param(
    [string]$PluginDir = (Join-Path $env:USERPROFILE ".gemini\config\plugins\agy-skill-manager"),
    [string]$DataDir = (Join-Path $env:USERPROFILE ".gemini\antigravity\plugin_data\agy-skill-manager")
)

$ErrorActionPreference = "Stop"

function Test-IsSameOrAncestor {
    param([string]$Candidate, [string]$Protected)
    if (-not $Candidate -or -not $Protected) {
        return $false
    }
    $candLower = $Candidate.TrimEnd('\', '/').ToLowerInvariant()
    $protLower = $Protected.TrimEnd('\', '/').ToLowerInvariant()
    if ($candLower -eq $protLower) {
        return $true
    }
    return $protLower.StartsWith($candLower + [System.IO.Path]::DirectorySeparatorChar)
}

function Resolve-SafeTargetDir {
    param([string]$RawPath)
    if ([string]::IsNullOrWhiteSpace($RawPath)) {
        throw "Refusing to remove empty path."
    }
    $trimmed = $RawPath.Trim()
    if (-not [System.IO.Path]::IsPathRooted($trimmed)) {
        throw "Refusing to remove relative path: '$RawPath'"
    }
    $segments = $trimmed -split '[\\/]'
    if ($segments -contains "." -or $segments -contains "..") {
        throw "Refusing to remove path containing traversal segments: '$RawPath'"
    }
    $full = [System.IO.Path]::GetFullPath($trimmed).TrimEnd('\', '/')
    $root = [System.IO.Path]::GetPathRoot($full).TrimEnd('\', '/')
    if (-not $full -or $full -ieq $root) {
        throw "Refusing to remove drive root: '$RawPath'"
    }
    if ($env:USERPROFILE) {
        $homeFull = [System.IO.Path]::GetFullPath($env:USERPROFILE).TrimEnd('\', '/')
        if (Test-IsSameOrAncestor -Candidate $full -Protected $homeFull) {
            throw "Refusing to remove user profile directory or its ancestor: '$RawPath'"
        }
    }
    $cwdFull = [System.IO.Path]::GetFullPath((Get-Location).ProviderPath).TrimEnd('\', '/')
    if (Test-IsSameOrAncestor -Candidate $full -Protected $cwdFull) {
        throw "Refusing to remove current working directory or its ancestor: '$RawPath'"
    }
    return $full
}

function Remove-SafeDirectory {
    param([string]$PathToRemove)
    if (-not (Test-Path -LiteralPath $PathToRemove)) {
        return $false
    }
    $item = Get-Item -LiteralPath $PathToRemove -Force
    if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        throw "Refusing to remove symbolic link or junction: '$PathToRemove'"
    }
    Remove-Item -LiteralPath $PathToRemove -Recurse -Force
    return $true
}

$SafePluginDir = Resolve-SafeTargetDir -RawPath $PluginDir
$SafeDataDir = Resolve-SafeTargetDir -RawPath $DataDir

$Removed = @()

if (Remove-SafeDirectory -PathToRemove $SafePluginDir) {
    $Removed += $SafePluginDir
}

if (Remove-SafeDirectory -PathToRemove $SafeDataDir) {
    $Removed += $SafeDataDir
}

if ($Removed.Count -eq 0) {
    Write-Host "agy-skill-manager is already clean (no plugin or data directories found)."
} else {
    Write-Host "Cleanly uninstalled agy-skill-manager with zero residue. Removed:"
    $Removed | ForEach-Object { Write-Host "  - $_" }
}
