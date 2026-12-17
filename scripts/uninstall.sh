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

is_same_or_ancestor() {
  local cand="$1"
  local prot="$2"
  [[ -n "$cand" && -n "$prot" && ( "$cand" == "$prot" || "$prot" == "$cand"/* ) ]]
}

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
  if [[ -z "$normalized" || "$normalized" == "/" || "$normalized" != /* || "/$normalized/" == *"/../"* || "/$normalized/" == *"/./"* ]]; then
    echo "Refusing to remove unsafe or relative path: '$target'" >&2
    exit 1
  fi
  if [[ -L "$normalized" ]]; then
    echo "Refusing to remove symbolic link: '$target'" >&2
    exit 1
  fi

  local home_norm="${HOME%/}"
  local home_real
  home_real="$(cd "$HOME" 2>/dev/null && pwd -P || printf '%s' "$home_norm")"
  home_real="${home_real%/}"
  local cwd_norm
  cwd_norm="$(pwd -P)"
  cwd_norm="${cwd_norm%/}"

  if is_same_or_ancestor "$normalized" "$home_norm" || is_same_or_ancestor "$normalized" "$home_real" || is_same_or_ancestor "$normalized" "$cwd_norm"; then
    echo "Refusing to remove home/working directory or its ancestor: '$target'" >&2
    exit 1
  fi
  if [[ -d "$normalized" ]]; then
    local real_dir
    real_dir="$(cd "$normalized" 2>/dev/null && pwd -P || true)"
    real_dir="${real_dir%/}"
    if [[ -n "$real_dir" ]]; then
      if [[ "$real_dir" == "/" ]] || is_same_or_ancestor "$real_dir" "$home_norm" || is_same_or_ancestor "$real_dir" "$home_real" || is_same_or_ancestor "$real_dir" "$cwd_norm"; then
        echo "Refusing to remove unsafe resolved path: '$target' -> '$real_dir'" >&2
        exit 1
      fi
    fi
  fi
  if [[ -e "$normalized" ]]; then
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
