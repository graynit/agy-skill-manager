param(
    [string]$TargetDir = (Join-Path $env:USERPROFILE ".gemini\config\plugins\agy-skill-manager"),
    [string]$PythonCommand = ""
)

$ErrorActionPreference = "Stop"

function Resolve-PythonExe {
    param([string]$Command)
    $cmdInfo = Get-Command $Command -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $cmdInfo) {
        return ""
    }
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $lines = @(& $cmdInfo.Source -c "import sys; print(sys.executable); raise SystemExit(0 if sys.version_info >= (3, 9) else 1)" 2>$null)
        if ($LASTEXITCODE -eq 0 -and $lines.Count -gt 0 -and $lines[0]) {
            $trimmed = ([string]$lines[0]).Trim()
            if ($trimmed) {
                return $trimmed
            }
        }
        return ""
    } catch {
        return ""
    } finally {
        $ErrorActionPreference = $prevPref
    }
}

function Resolve-Python3Command {
    param([string]$Override = "")
    if ($Override) {
        $exe = Resolve-PythonExe $Override
        if (-not $exe) {
            throw "Specified Python command '$Override' is unavailable or older than Python 3.9."
        }
        return @{ Invoker = $exe; ConfigCommand = $exe }
    }
    foreach ($cand in @("python", "python3")) {
        $exe = Resolve-PythonExe $cand
        if ($exe) {
            return @{ Invoker = $exe; ConfigCommand = $exe }
        }
    }
    $pyCmd = Get-Command "py" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pyCmd) {
        $prevPref = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $pyLines = @(& py -3 -c "import sys; print(sys.executable); raise SystemExit(0 if sys.version_info >= (3, 9) else 1)" 2>$null)
            if ($LASTEXITCODE -eq 0 -and $pyLines.Count -gt 0 -and $pyLines[0]) {
                $pyExe = ([string]$pyLines[0]).Trim()
                if ($pyExe) {
                    return @{ Invoker = $pyExe; ConfigCommand = $pyExe }
                }
            }
        } catch {
        } finally {
            $ErrorActionPreference = $prevPref
        }
    }
    throw "Python 3.9+ is required (tried 'python', 'python3', 'py -3')."
}

$PyInfo = Resolve-Python3Command -Override $PythonCommand

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent $ScriptDir

$ResolvedProjectRoot = [System.IO.Path]::GetFullPath($ProjectRoot).TrimEnd('\', '/')
$ResolvedTargetDir = [System.IO.Path]::GetFullPath($TargetDir).TrimEnd('\', '/')
if ($ResolvedTargetDir -ieq $ResolvedProjectRoot) {
    throw "Refusing to install into the source repository itself: '$ResolvedTargetDir'"
}

Write-Host "Installing agy-skill-manager from '$ProjectRoot' to '$TargetDir'..."

New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null

# Overwrite files in-place so an active MCP server CWD handle on Windows does not fail directory removal
Copy-Item -Force (Join-Path $ProjectRoot "plugin.json") (Join-Path $TargetDir "plugin.json")

$SrcMcp = Join-Path $ProjectRoot "mcp_config.json"
$DstMcp = Join-Path $TargetDir "mcp_config.json"
$PyWriteScript = @'
import json, os, pathlib, sys, uuid
src, dst, cmd = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3]
cfg = json.loads(src.read_text(encoding="utf-8"))
cfg.setdefault("mcpServers", {}).setdefault("skill-manager", {})["command"] = cmd
tmp = dst.parent / f".{dst.name}.{uuid.uuid4().hex}.tmp"
try:
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, dst)
except Exception:
    if tmp.exists():
        tmp.unlink()
    raise
'@
$PyWriteScript | & $PyInfo.Invoker - $SrcMcp $DstMcp $PyInfo.ConfigCommand
if ($LASTEXITCODE -ne 0) {
    throw "Failed to write '$DstMcp' using '$($PyInfo.Invoker)'."
}

foreach ($sub in @("assets", "ui")) {
    $destSub = Join-Path $TargetDir $sub
    New-Item -ItemType Directory -Force -Path $destSub | Out-Null
    Get-ChildItem -File (Join-Path $ProjectRoot $sub) | ForEach-Object {
        Copy-Item -Force $_.FullName (Join-Path $destSub $_.Name)
    }
}

$ServerDest = Join-Path $TargetDir "server"
New-Item -ItemType Directory -Force -Path $ServerDest | Out-Null
Get-ChildItem -File (Join-Path $ProjectRoot "server") -Filter "*.py" | ForEach-Object {
    Copy-Item -Force $_.FullName (Join-Path $ServerDest $_.Name)
}

Write-Host "Installed successfully at: $TargetDir (Python command: $($PyInfo.ConfigCommand))"
