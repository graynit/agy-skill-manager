#!/usr/bin/env bash
set -euo pipefail

TARGET_DIR="${HOME}/.gemini/config/plugins/agy-skill-manager"
PYTHON_OVERRIDE=""

usage() {
  cat <<'EOF'
Usage: install.sh [--target-dir <dir>] [--python <cmd>] [<target_dir>]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target-dir)
      [[ $# -ge 2 ]] || { echo "Missing value for --target-dir" >&2; exit 1; }
      TARGET_DIR="$2"
      shift 2
      ;;
    --python)
      [[ $# -ge 2 ]] || { echo "Missing value for --python" >&2; exit 1; }
      PYTHON_OVERRIDE="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
    *)
      TARGET_DIR="$1"
      shift
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

verify_python() {
  local cand="$1"
  local resolved=""
  if [[ "$cand" == */* ]]; then
    [[ -x "$cand" ]] || return 1
    resolved="$cand"
  else
    resolved="$(command -v "$cand" 2>/dev/null || true)"
    [[ -n "$resolved" && -x "$resolved" ]] || return 1
  fi
  "$resolved" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)" >/dev/null 2>&1 || return 1
  printf '%s\n' "$resolved"
}

RESOLVED_PY=""
if [[ -n "$PYTHON_OVERRIDE" ]]; then
  RESOLVED_PY="$(verify_python "$PYTHON_OVERRIDE" || true)"
  if [[ -z "$RESOLVED_PY" ]]; then
    echo "Error: Specified Python command '$PYTHON_OVERRIDE' is unavailable or older than Python 3.9." >&2
    exit 1
  fi
else
  for cand in python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3 python; do
    RESOLVED_PY="$(verify_python "$cand" || true)"
    if [[ -n "$RESOLVED_PY" ]]; then
      break
    fi
  done
  if [[ -z "$RESOLVED_PY" ]]; then
    echo "Error: Python 3.9+ is required. On macOS, run 'xcode-select --install' or 'brew install python3'." >&2
    exit 1
  fi
fi

echo "Installing agy-skill-manager from '${PROJECT_ROOT}' to '${TARGET_DIR}'..."

TARGET_NORM="${TARGET_DIR%/}"
if [[ -d "$TARGET_DIR" ]]; then
  TARGET_REAL="$(cd "$TARGET_DIR" && pwd -P)"
  if [[ "$TARGET_REAL" == "$PROJECT_ROOT" ]]; then
    echo "Error: Refusing to install into the source repository itself: '${TARGET_REAL}'" >&2
    exit 1
  fi
elif [[ "$TARGET_NORM" == "$PROJECT_ROOT" ]]; then
  echo "Error: Refusing to install into the source repository itself: '${TARGET_NORM}'" >&2
  exit 1
fi

mkdir -p "${TARGET_DIR}" "${TARGET_DIR}/assets" "${TARGET_DIR}/ui" "${TARGET_DIR}/server"
cp -f "${PROJECT_ROOT}/plugin.json" "${TARGET_DIR}/plugin.json"

for sub in assets ui; do
  while IFS= read -r -d '' file; do
    cp -f "$file" "${TARGET_DIR}/${sub}/$(basename "$file")"
  done < <(find "${PROJECT_ROOT}/${sub}" -maxdepth 1 -type f -print0)
done

while IFS= read -r -d '' file; do
  cp -f "$file" "${TARGET_DIR}/server/$(basename "$file")"
done < <(find "${PROJECT_ROOT}/server" -maxdepth 1 -type f -name '*.py' -print0)

"$RESOLVED_PY" -c '
import json, os, pathlib, sys, uuid
src, dst, cmd = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3]
cfg = json.loads(src.read_text(encoding="utf-8"))
cfg.setdefault("mcpServers", {}).setdefault("skill-manager", {})["command"] = cmd
tmp = dst.parent / f".{dst.name}.{uuid.uuid4().hex}.tmp"
try:
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, dst)
except Exception:
    if tmp.exists():
        tmp.unlink()
    raise
' "${PROJECT_ROOT}/mcp_config.json" "${TARGET_DIR}/mcp_config.json" "${RESOLVED_PY}"

echo "Installed successfully at: ${TARGET_DIR} (Python command: ${RESOLVED_PY})"
