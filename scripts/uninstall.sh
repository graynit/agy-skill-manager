#!/usr/bin/env bash
set -euo pipefail

PLUGIN_DIR="${HOME}/.gemini/config/plugins/agy-skill-manager"
DATA_DIR="${HOME}/.gemini/antigravity/plugin_data/agy-skill-manager"

usage() {
  cat <<'EOF'
Usage: uninstall.sh [--plugin-dir <dir>] [--data-dir <dir>]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --plugin-dir)
      [[ $# -ge 2 ]] || { echo "Missing value for --plugin-dir" >&2; exit 1; }
      PLUGIN_DIR="$2"
      shift 2
      ;;
    --data-dir)
      [[ $# -ge 2 ]] || { echo "Missing value for --data-dir" >&2; exit 1; }
      DATA_DIR="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

safe_remove_dir() {
  local target="$1"
  if [[ -z "${target// /}" ]]; then
    echo "Refusing to remove empty path." >&2
    exit 1
  fi
  local normalized="$target"
  while [[ "$normalized" == */ && "$normalized" != "/" ]]; do
    normalized="${normalized%/}"
  done
  local home_norm="${HOME%/}"
  local cwd_norm
  cwd_norm="$(pwd -P)"
  if [[ -z "$normalized" || "$normalized" == "/" || "$normalized" == "." || "$normalized" == ".." || "$normalized" == "$home_norm" || "$normalized" == "$cwd_norm" ]]; then
    echo "Refusing to remove unsafe path: '$target'" >&2
    exit 1
  fi
  if [[ -d "$normalized" ]]; then
    local real_dir
    real_dir="$(cd "$normalized" 2>/dev/null && pwd -P || true)"
    if [[ -n "$real_dir" && ( "$real_dir" == "/" || "$real_dir" == "$home_norm" || "$real_dir" == "$cwd_norm" ) ]]; then
      echo "Refusing to remove unsafe resolved path: '$target' -> '$real_dir'" >&2
      exit 1
    fi
  fi
  if [[ -e "$normalized" || -L "$normalized" ]]; then
    rm -rf -- "$normalized"
    REMOVED+=("$normalized")
  fi
}

REMOVED=()
safe_remove_dir "$PLUGIN_DIR"
safe_remove_dir "$DATA_DIR"

if [[ ${#REMOVED[@]} -eq 0 ]]; then
  echo "agy-skill-manager is already clean (no plugin or data directories found)."
else
  echo "Cleanly uninstalled agy-skill-manager with zero residue. Removed:"
  for item in "${REMOVED[@]}"; do
    echo "  - $item"
  done
fi
