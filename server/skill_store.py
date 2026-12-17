"""Core skill discovery, settings storage, and per-project config management."""

from __future__ import annotations

import collections
import json
import os
import re
import stat
import threading
import time
import urllib.parse
import uuid
import zlib
from pathlib import Path
from typing import Any

SKIP_DIRS = frozenset({
    ".git",
    ".agents",
    ".agent",
    "_agents",
    "_agent",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dsh-plugin",
    "tests",
    "assets",
    ".github",
})

CONTAINER_DIRS = frozenset({
    "skills",
    "skill",
    "packages",
    "plugins",
})

MAX_SCAN_DEPTH = 3
MAX_DESC_LEN = 320
MAX_NAME_LEN = 128
MAX_SKILL_FILE_BYTES = 512 * 1024
MAX_JSON_FILE_BYTES = 2 * 1024 * 1024
_WORKSPACE_MAP_CACHE_MAX = 128
_WIN_RESERVED_NAMES = frozenset({
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})

DEP_KEYS = frozenset({
    "dependencies",
    "depends_on",
    "dependson",
    "requires",
    "required_skills",
    "requiredskills",
    "prerequisites",
    "prerequisite_skills",
    "prereqs",
})
_REL_REF_RE = re.compile(r"\.\./([A-Za-z0-9_.-]+)(?:/|\b)")


def _norm_key(path: Path | str) -> str:
    """Return a canonical, case-normalized path key safe for cross-platform lookup."""
    resolved = str(Path(path).expanduser().resolve(strict=False))
    return os.path.normcase(os.path.normpath(resolved))


def _fast_norm_resolved(resolved_path: str) -> str:
    """Normalize an already-resolved path string without redundant filesystem syscalls."""
    return os.path.normcase(os.path.normpath(resolved_path))


def _norm_dir_name(dir_name: str) -> str:
    """Normalize a skill directory name consistently with host OS path casing."""
    return os.path.normcase(dir_name.strip())


def _to_posix(path: Path | str) -> str:
    """Return a resolved POSIX-style path string suitable for skills.json entries."""
    return Path(path).expanduser().resolve(strict=False).as_posix()


def _safe_is_dir(path: Path) -> bool:
    """Return True if path is an accessible directory, False on missing or OSError."""
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_is_file(path: Path) -> bool:
    """Return True if path is an accessible regular file, False on missing or OSError."""
    try:
        return path.is_file()
    except OSError:
        return False


def _check_dir_access(path: Path) -> tuple[bool, bool]:
    """Return (exists_as_dir, inaccessible) without raising OSError."""
    try:
        return path.is_dir(), False
    except PermissionError:
        return False, True
    except OSError:
        return False, False


def _is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path is a symlink or Windows reparse point (including NTFS junctions)."""
    try:
        if path.is_symlink():
            return True
        st = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if os.name == "nt":
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if getattr(st, "st_file_attributes", 0) & reparse_flag:
            return True
    return False


def _entry_is_real_dir(entry: os.DirEntry[str]) -> bool:
    """Return True if DirEntry is a non-symlink, non-reparse directory."""
    try:
        if not entry.is_dir(follow_symlinks=False):
            return False
        if os.name == "nt":
            st = entry.stat(follow_symlinks=False)
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            if getattr(st, "st_file_attributes", 0) & reparse_flag:
                return False
        return True
    except OSError:
        return False


def _is_real_dir(path: Path) -> bool:
    """Return True if path is an accessible, non-symlink, non-reparse directory."""
    return (not _is_reparse_or_symlink(path)) and _safe_is_dir(path)


def _guard_skills_dir_not_linked(skills_dir: Path, is_global: bool) -> None:
    """Refuse operating through a symlinked or junctioned .agents or skills directory."""
    if not is_global and _is_reparse_or_symlink(skills_dir.parent):
        raise ValueError(f"Refusing to access symbolic link or junction '.agents' directory: '{skills_dir.parent}'")
    if _is_reparse_or_symlink(skills_dir):
        raise ValueError(f"Refusing to access symbolic link or junction skills directory: '{skills_dir}'")


def _validate_dir_name(raw_dir_name: Any) -> str:
    """Validate a single-segment skill directory name against traversal, ADS, and reserved names."""
    if not isinstance(raw_dir_name, str):
        raise ValueError(f"Invalid skill directory name: {raw_dir_name!r}")
    dir_name = raw_dir_name.strip()
    if (
        not dir_name
        or dir_name in (".", "..")
        or "/" in dir_name
        or "\\" in dir_name
        or ":" in dir_name
        or "\x00" in dir_name
        or any(ord(c) < 32 for c in dir_name)
        or dir_name.endswith((".", " "))
        or dir_name.split(".", 1)[0].lower() in _WIN_RESERVED_NAMES
    ):
        raise ValueError(f"Invalid skill directory name: {raw_dir_name!r}")
    p = Path(dir_name)
    if p.name != dir_name or p.drive:
        raise ValueError(f"Invalid skill directory name: {raw_dir_name!r}")
    return dir_name


def _ensure_child_path(parent_dir: Path, dir_name: str) -> Path:
    """Join dir_name onto parent_dir and verify strict direct-child containment."""
    try:
        parent_resolved = parent_dir.resolve(strict=False)
    except OSError:
        parent_resolved = Path(os.path.abspath(str(parent_dir)))
    child = parent_resolved / dir_name
    if (
        _fast_norm_resolved(str(child.parent)) != _fast_norm_resolved(str(parent_resolved))
        or _norm_dir_name(child.name) != _norm_dir_name(dir_name)
    ):
        raise ValueError(f"Invalid skill directory name: {dir_name!r}")
    return child


def _resolve_skill_group(root_path: Path, sub_path: Path) -> str:
    """Compute display group for sub_path under root_path, preserving repo root folder names."""
    if root_path.is_absolute():
        root_resolved = root_path
    else:
        try:
            root_resolved = root_path.resolve(strict=False)
        except OSError:
            root_resolved = root_path
    try:
        rel_parts = sub_path.relative_to(root_resolved).parts
    except ValueError:
        try:
            root_resolved = root_path.resolve(strict=False)
            rel_parts = sub_path.relative_to(root_resolved).parts
        except (ValueError, OSError):
            parent_dir = sub_path.parent
            if _norm_key(parent_dir) == _norm_key(root_resolved):
                return root_resolved.name or str(root_resolved)
            return parent_dir.name

    intermediate = rel_parts[:-1]
    if not intermediate:
        return root_resolved.name or str(root_resolved)

    for part in intermediate:
        if part.lower() not in CONTAINER_DIRS:
            return part

    return root_resolved.name or str(root_resolved)


def validate_dir_path(raw: str, *, must_exist: bool = False) -> Path:
    """Validate and resolve a local directory path, rejecting traversal or bad inputs."""
    if not isinstance(raw, str):
        raise ValueError("Path must be a string.")
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Path cannot be empty.")
    if "\x00" in cleaned:
        raise ValueError("Path contains null bytes.")

    # Reject relative path segments (such as '..' or non-anchored relative paths).
    normalized_slashes = cleaned.replace("\\", "/")
    parts = [p for p in normalized_slashes.split("/") if p]
    if ".." in parts:
        raise ValueError("Path must not contain '..' traversal segments.")

    expanded = Path(cleaned).expanduser()
    if not expanded.is_absolute():
        raise ValueError("Path must be an absolute path or start with '~/'.")

    try:
        resolved = expanded.resolve(strict=False)
    except OSError as exc:
        if must_exist:
            raise ValueError(f"Directory is not accessible: {expanded}") from exc
        resolved = Path(os.path.abspath(str(expanded)))

    try:
        exists = resolved.exists()
        is_dir = resolved.is_dir() if exists else False
    except OSError as exc:
        if must_exist:
            raise ValueError(f"Directory is not accessible: {resolved}") from exc
        return resolved

    if exists:
        if not is_dir:
            raise ValueError(f"Path exists but is not a directory: {resolved}")
    elif must_exist:
        raise ValueError(f"Directory does not exist: {resolved}")

    return resolved


def _folder_uri_to_path(uri: str) -> Path | None:
    """Safely convert a file:// folderUri from Antigravity project metadata into a Path."""
    if not isinstance(uri, str):
        return None
    raw = uri.strip()
    if not raw or "\x00" in raw:
        return None

    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() != "file":
        return None

    decoded_path = urllib.parse.unquote(parsed.path or "")
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        # UNC path like file://server/share/dir -> \\server\share\dir
        candidate = f"//{parsed.netloc}{decoded_path}"
    else:
        # Windows drive path like file:///h%3A/AI_project/math -> h:/AI_project/math
        if (
            os.name == "nt"
            and len(decoded_path) >= 3
            and decoded_path[0] == "/"
            and decoded_path[1].isalpha()
            and decoded_path[2] == ":"
            and (len(decoded_path) == 3 or decoded_path[3] == "/")
        ):
            candidate = decoded_path[1:]
        else:
            candidate = decoded_path

    try:
        return validate_dir_path(candidate, must_exist=False)
    except ValueError:
        return None


def _strip_quotes(text: str) -> str:
    """Strip matching surrounding single or double quotes, decoding JSON double-quoted strings."""
    s = text.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
            if isinstance(decoded, str):
                return decoded.strip()
        except json.JSONDecodeError:
            pass
        return s[1:-1].strip()
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'").strip()
    return s


def _strip_inline_comment(text: str) -> str:
    """Strip an unquoted YAML inline '# ...' comment from a single scalar or list item."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "#" and (idx == 0 or text[idx - 1] in (" ", "\t")):
            return text[:idx].rstrip()
    return text.rstrip()


def _sanitize_skill_name(raw_name: str, fallback: str) -> str:
    """Normalize a skill display name onto one safe line without control chars or backticks."""
    cleaned = "".join(ch if ord(ch) >= 32 else " " for ch in raw_name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().replace("`", "'")
    if not cleaned:
        fb = "".join(ch if ord(ch) >= 32 else " " for ch in fallback)
        cleaned = re.sub(r"\s+", " ", fb).strip().replace("`", "'") or fallback
    if len(cleaned) > MAX_NAME_LEN:
        cleaned = cleaned[: MAX_NAME_LEN - 1].rstrip() + "…"
    return cleaned


def _read_text_capped(path: Path, max_bytes: int) -> str:
    """Read at most max_bytes from path as UTF-8 text."""
    with open(path, "rb") as fh:
        raw_bytes = fh.read(max_bytes)
    return raw_bytes.decode("utf-8", errors="replace")


def _extract_dep_items(fm_lines: list[str], idx: int, rest: str, base_indent: int) -> tuple[list[str], int]:
    """Parse an inline list, YAML block list, or scalar token for a dependency key."""
    items: list[str] = []
    rest = _strip_inline_comment(rest).strip()
    if rest.startswith("[") and rest.endswith("]"):
        inner = rest[1:-1]
        for part in inner.split(","):
            tok = _strip_quotes(part.strip())
            if tok:
                items.append(tok)
        return items, idx + 1

    if rest:
        tok = _strip_quotes(rest)
        # Accept clean skill identifiers (single token or comma-separated), skip prose sentences.
        if tok and " " not in tok:
            for part in tok.split(","):
                p = part.strip()
                if p:
                    items.append(p)
        return items, idx + 1

    j = idx + 1
    while j < len(fm_lines):
        nxt = fm_lines[j]
        nxt_stripped = nxt.lstrip()
        if not nxt_stripped or nxt_stripped.startswith("#"):
            j += 1
            continue
        indent = len(nxt) - len(nxt.lstrip(" "))
        is_bullet = nxt_stripped.startswith("-")
        if indent < base_indent or (indent == base_indent and not is_bullet):
            break
        bullet = re.match(r"^\s*-\s+(.+)$", nxt)
        if bullet:
            raw_item = _strip_inline_comment(bullet.group(1)).strip()
            tok = _strip_quotes(raw_item)
            if tok and " " not in tok:
                items.append(tok)
            j += 1
        else:
            break
    return items, j


def parse_skill_metadata(skill_dir: Path, *, raw_text: str | None = None) -> dict[str, Any]:
    """Parse SKILL.md frontmatter + relative sibling references in SKILL.md/manifest.yaml."""
    skill_md = skill_dir / "SKILL.md"
    fallback_name = skill_dir.name
    if raw_text is None:
        try:
            raw_text = _read_text_capped(skill_md, MAX_SKILL_FILE_BYTES)
        except OSError:
            return {"name": fallback_name, "description": "", "declared_deps": [], "relative_refs": []}

    raw = raw_text.lstrip("\ufeff")
    lines = raw.splitlines()
    name = fallback_name
    description = ""
    declared_deps: list[str] = []

    if lines and lines[0].strip() == "---":
        fm_lines: list[str] = []
        closed = False
        for line in lines[1:]:
            if line.strip() in ("---", "..."):
                closed = True
                break
            fm_lines.append(line)

        if closed:
            i = 0
            while i < len(fm_lines):
                line = fm_lines[i]
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    i += 1
                    continue

                indent = len(line) - len(line.lstrip(" "))
                match = re.match(r"^\s*([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
                if not match:
                    i += 1
                    continue

                key = match.group(1)
                key_lower = key.lower()
                rest = match.group(2).strip()

                if indent == 0 and key in ("name", "description"):
                    if rest in (">-", ">", "|-", "|", ">+", "|+"):
                        literal = rest.startswith("|")
                        block: list[str] = []
                        j = i + 1
                        blk_indent: int | None = None
                        while j < len(fm_lines):
                            nxt = fm_lines[j]
                            if not nxt.strip():
                                block.append("")
                                j += 1
                                continue
                            nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                            if nxt_indent == 0:
                                break
                            if blk_indent is None:
                                blk_indent = nxt_indent
                            block.append(nxt[min(nxt_indent, blk_indent):].rstrip())
                            j += 1
                        value = "\n".join(block) if literal else " ".join(p.strip() for p in block if p.strip())
                        i = j
                    else:
                        value = _strip_quotes(rest)
                        i += 1
                        if value and not rest.startswith(("'", '"')):
                            extra: list[str] = []
                            while i < len(fm_lines):
                                nxt = fm_lines[i]
                                if nxt.startswith((" ", "\t")) and not re.match(r"^\s+[A-Za-z0-9_-]+\s*:", nxt):
                                    extra.append(nxt.strip())
                                    i += 1
                                else:
                                    break
                            if extra:
                                value = " ".join([value, *extra])

                    if key == "name" and value:
                        name = value
                    elif key == "description" and value:
                        description = value
                elif key_lower in DEP_KEYS:
                    dep_items, i = _extract_dep_items(fm_lines, i, rest, indent)
                    for d in dep_items:
                        if d not in declared_deps:
                            declared_deps.append(d)
                else:
                    i += 1
        else:
            description = _extract_first_paragraph(lines)
    else:
        description = _extract_first_paragraph(lines)

    name = _sanitize_skill_name(name, fallback_name)
    description = re.sub(r"\s+", " ", description).strip()
    if len(description) > MAX_DESC_LEN:
        description = description[: MAX_DESC_LEN - 1].rstrip() + "…"

    rel_refs: list[str] = []
    seen_refs: set[str] = set()
    for match_ref in _REL_REF_RE.findall(raw):
        if match_ref != skill_dir.name and match_ref not in seen_refs:
            seen_refs.add(match_ref)
            rel_refs.append(match_ref)

    manifest_path = skill_dir / "manifest.yaml"
    if _safe_is_file(manifest_path):
        try:
            m_text = _read_text_capped(manifest_path, MAX_SKILL_FILE_BYTES)
            for match_ref in _REL_REF_RE.findall(m_text):
                if match_ref != skill_dir.name and match_ref not in seen_refs:
                    seen_refs.add(match_ref)
                    rel_refs.append(match_ref)
        except OSError:
            pass

    return {
        "name": name,
        "description": description,
        "declared_deps": declared_deps,
        "relative_refs": rel_refs,
    }


def parse_frontmatter(skill_md: Path) -> tuple[str, str]:
    """Parse YAML frontmatter name and description safely using stdlib only."""
    meta = parse_skill_metadata(skill_md.parent)
    return meta["name"], meta["description"]


def _extract_first_paragraph(lines: list[str]) -> str:
    """Fallback summary from first non-heading line of SKILL.md."""
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and s != "---":
            if len(s) > MAX_DESC_LEN:
                return s[: MAX_DESC_LEN - 1].rstrip() + "…"
            return s
    return ""


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """Atomically write raw bytes to target via temporary file + os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
        max_attempts = 5 if os.name == "nt" else 1
        for attempt in range(max_attempts):
            try:
                os.replace(tmp_path, target)
                break
            except PermissionError:
                if attempt + 1 >= max_attempts:
                    raise
                time.sleep(0.015 * (attempt + 1))
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _atomic_write_text(target: Path, text: str) -> None:
    """Atomically write UTF-8 text to target via temporary file + os.replace."""
    _atomic_write_bytes(target, text.encode("utf-8"))


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON to target via temporary file + os.replace."""
    _atomic_write_text(target, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


MANAGED_MARKER = "managed-by: agy-skill-manager"
_PROXY_META_RE = re.compile(r"<!--\s*managed-by:\s*agy-skill-manager;\s*(\{.*?\})\s*-->")
GLOBAL_WORKSPACE_ID = "__GLOBAL__"
_GIT_EXCLUDE_MARKER = "# managed-by: agy-skill-manager"


def _list_skill_aux_entries(source_dir: Path, limit: int = 12) -> list[str]:
    """List top-level non-hidden subdirectories/files (excluding SKILL.md) inside source_dir."""
    entries: list[tuple[bool, str]] = []
    try:
        with os.scandir(source_dir) as it:
            for entry in it:
                name = entry.name
                if name.startswith(".") or name == "SKILL.md" or name in SKIP_DIRS:
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=True)
                except OSError:
                    continue
                entries.append((is_dir, f"{name}/" if is_dir else name))
    except OSError:
        return []
    entries.sort(key=lambda item: (not item[0], item[1].lower()))
    return [label for _, label in entries[:limit]]


def _resolve_git_exclude_target(ws: Path) -> tuple[Path, str, bool] | None:
    """Resolve (git_info_exclude_path, exclude_pattern, is_shared_worktree) if ws belongs to a Git repository."""
    try:
        ws_resolved = ws.resolve(strict=False)
    except OSError:
        return None

    for candidate in (ws_resolved, *ws_resolved.parents):
        dot_git = candidate / ".git"
        try:
            has_git_dir = dot_git.is_dir()
            has_git_file = False if has_git_dir else dot_git.is_file()
        except OSError:
            return None

        if not has_git_dir and not has_git_file:
            continue

        is_shared_worktree = False
        if has_git_dir:
            common_git_dir = dot_git
            wt_dir = common_git_dir / "worktrees"
            if _safe_is_dir(wt_dir):
                try:
                    with os.scandir(wt_dir) as it:
                        for entry in it:
                            try:
                                if entry.is_dir(follow_symlinks=False):
                                    is_shared_worktree = True
                                    break
                            except OSError:
                                continue
                except OSError:
                    pass
        else:
            try:
                raw_git = dot_git.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
            gitdir_str = ""
            for line in raw_git.splitlines():
                stripped = line.strip()
                if stripped.lower().startswith("gitdir:"):
                    gitdir_str = stripped.split(":", 1)[1].strip()
                    break
            if not gitdir_str:
                return None
            git_dir = Path(gitdir_str).expanduser()
            if not git_dir.is_absolute():
                git_dir = (candidate / git_dir).resolve(strict=False)
            else:
                git_dir = git_dir.resolve(strict=False)
            common_git_dir = git_dir
            commondir_file = git_dir / "commondir"
            if _safe_is_file(commondir_file):
                is_shared_worktree = True
                try:
                    rel_common = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    rel_common = ""
                if rel_common:
                    c_path = Path(rel_common).expanduser()
                    common_git_dir = (
                        c_path.resolve(strict=False)
                        if c_path.is_absolute()
                        else (git_dir / c_path).resolve(strict=False)
                    )

        try:
            rel_ws = ws_resolved.relative_to(candidate)
        except ValueError:
            return None
        if rel_ws == Path("."):
            pattern = "/.agents/skills/"
        else:
            pattern = f"/{rel_ws.as_posix()}/.agents/skills/"
        return common_git_dir / "info" / "exclude", pattern, is_shared_worktree
    return None


def _ensure_git_exclude(ws: Path) -> bool:
    """Ensure workspace .agents/skills/ is locally excluded in .git/info/exclude without touching .gitignore."""
    target = _resolve_git_exclude_target(ws)
    if target is None:
        return False
    exclude_path, pattern, _shared = target
    try:
        existing_text = exclude_path.read_text(encoding="utf-8", errors="replace") if _safe_is_file(exclude_path) else ""
    except OSError:
        return False

    existing_patterns = {
        line.strip()
        for line in existing_text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    equivalent_patterns = {pattern}
    if pattern == "/.agents/skills/":
        equivalent_patterns.update({".agents/skills/", ".agents/skills", "/.agents/skills", ".agents/", "/.agents/"})
    if existing_patterns & equivalent_patterns:
        return False

    prefix = ""
    if existing_text:
        prefix = "" if existing_text.endswith("\n") else "\n"
    new_text = f"{existing_text}{prefix}{_GIT_EXCLUDE_MARKER}\n{pattern}\n"
    try:
        _atomic_write_text(exclude_path, new_text)
        return True
    except OSError:
        return False


def _cleanup_git_exclude(ws: Path) -> bool:
    """Remove only the managed exclude block written by agy-skill-manager from .git/info/exclude."""
    target = _resolve_git_exclude_target(ws)
    if target is None:
        return False
    exclude_path, pattern, is_shared_worktree = target
    if is_shared_worktree:
        return False
    if not _safe_is_file(exclude_path):
        return False
    try:
        lines = exclude_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False

    kept: list[str] = []
    i = 0
    modified = False
    while i < len(lines):
        if (
            i + 1 < len(lines)
            and lines[i].strip() == _GIT_EXCLUDE_MARKER
            and lines[i + 1].strip() == pattern
        ):
            modified = True
            i += 2
            continue
        kept.append(lines[i])
        i += 1

    if not modified:
        return False

    new_text = ("\n".join(kept) + "\n") if kept else ""
    try:
        _atomic_write_text(exclude_path, new_text)
        return True
    except OSError:
        return False


def _render_proxy_skill_md(
    name: str,
    description: str,
    parent_dir: Path,
    dir_name: str,
    dependencies: list[dict[str, Any]] | None = None,
) -> str:
    """Render a lightweight managed proxy SKILL.md pointing to the original skill directory."""
    source_dir = _ensure_child_path(parent_dir, dir_name)
    source_parent = source_dir.parent
    source_md = source_dir / "SKILL.md"
    aux_entries = _list_skill_aux_entries(source_dir)
    aux_text = (
        ", ".join(f"`{entry}`" for entry in aux_entries)
        if aux_entries
        else "`references/`, `scripts/`, `tools/`, `assets/`, `manifest.yaml`"
    )
    meta_json = json.dumps(
        {
            "source_parent": _to_posix(parent_dir),
            "source_dir": dir_name,
            "source_md": _to_posix(source_md),
        },
        ensure_ascii=False,
    ).replace("--", "\\u002d\\u002d")
    display_name = _sanitize_skill_name(name or dir_name, dir_name)
    safe_name = json.dumps(display_name, ensure_ascii=False)
    safe_desc = json.dumps(description or f"Managed proxy for {display_name}", ensure_ascii=False)

    lines = [
        "---",
        f"name: {safe_name}",
        f"description: {safe_desc}",
        "---",
        f"<!-- {MANAGED_MARKER}; {meta_json} -->",
        "",
        f"# {display_name}",
        "",
        f"Before executing this skill, read the full governing instructions at `{source_md}` and follow them strictly.",
        "",
        "## Path Resolution Rules (MANDATORY)",
        f"- Real `<SKILL_ROOT>`: `{source_dir}`",
        f"- Real `<SKILL_PARENT>`: `{source_parent}`",
        f"- NEVER look up relative paths inside this proxy directory (`.agents/skills/{dir_name}`) or the workspace CWD.",
        f"- Join every relative path in `{source_md}` or referenced files (`manifest.yaml`, workflows, docs) onto `{source_dir}` (`<SKILL_ROOT>/<relative_path>`) for both file reads and script executions (for example: {aux_text}).",
        f"- Resolve sibling references (`../<other-skill>/...`) under `{source_parent}` (`<SKILL_PARENT>/<other-skill>/...`), NOT `.agents/skills/`.",
    ]
    if dependencies:
        lines.append("")
        lines.append("## Linked Prerequisites")
        for dep in dependencies:
            dep_name = _sanitize_skill_name(str(dep.get("name") or dep.get("dir_name") or ""), str(dep.get("dir_name") or "dependency"))
            dep_root = dep.get("skill_path") or str(Path(dep["skill_md_path"]).parent)
            lines.append(f"- `{dep_name}`: `{dep['skill_md_path']}` (`<SKILL_ROOT>`: `{dep_root}`)")
    lines.append("")
    return "\n".join(lines)


def _parse_managed_proxy_text(head: str) -> tuple[str, str] | None:
    """Parse managed-by metadata from the first 4096 chars of a SKILL.md string."""
    snippet = head[:4096]
    if MANAGED_MARKER not in snippet:
        return None
    match = _PROXY_META_RE.search(snippet)
    if not match:
        return None
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    src_parent = payload.get("source_parent")
    src_dir = payload.get("source_dir")
    if isinstance(src_parent, str) and src_parent.strip() and isinstance(src_dir, str) and src_dir.strip():
        try:
            norm_parent = _norm_key(src_parent)
        except (OSError, ValueError):
            return None
        return norm_parent, _norm_dir_name(src_dir)
    return None


def _parse_managed_proxy(skill_md: Path) -> tuple[str, str] | None:
    """If skill_md is managed by agy-skill-manager, return (norm_parent_key, dir_name); else None."""
    if not _safe_is_file(skill_md):
        return None
    try:
        head = _read_text_capped(skill_md, 4096)
    except OSError:
        return None
    return _parse_managed_proxy_text(head)


def _iter_managed_proxies(skills_dir: Path) -> list[tuple[Path, tuple[str, str] | None, bool]]:
    """Scan real child directories under skills_dir and return (dir_path, managed_owner, has_skill_md)."""
    results: list[tuple[Path, tuple[str, str] | None, bool]] = []
    if not _safe_is_dir(skills_dir):
        return results
    try:
        with os.scandir(skills_dir) as it:
            for entry in it:
                try:
                    if not _entry_is_real_dir(entry):
                        continue
                    sk_dir = Path(entry.path).resolve(strict=False)
                    sk_md = sk_dir / "SKILL.md"
                    has_md = _safe_is_file(sk_md)
                    parsed = _parse_managed_proxy(sk_md) if has_md else None
                    results.append((sk_dir, parsed, has_md))
                except OSError:
                    continue
    except OSError:
        return results
    return results


def _remove_managed_proxy_dir(proxy_dir: Path, *, ignore_errors: bool = False) -> bool:
    """Delete only SKILL.md inside a managed proxy dir and rmdir if empty, preserving user sibling files."""
    if not _is_real_dir(proxy_dir):
        return False
    proxy_md = proxy_dir / "SKILL.md"
    if _is_reparse_or_symlink(proxy_md):
        if not ignore_errors:
            raise ValueError(f"Refusing to remove symbolic link or junction SKILL.md: '{proxy_md}'")
        return False
    try:
        proxy_md.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        if not ignore_errors:
            raise
        return False
    try:
        if not any(proxy_dir.iterdir()):
            proxy_dir.rmdir()
    except OSError:
        pass
    return True


def _read_json_dict(path: Path) -> dict[str, Any]:
    """Read a bounded JSON object from path, returning {} if missing, oversized, or invalid."""
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_JSON_FILE_BYTES:
            return {}
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


class SkillStore:
    """Thread-safe manager for skill discovery, settings, and per-project toggles."""

    def __init__(
        self,
        data_dir: Path | str | None = None,
        projects_dir: Path | str | None = None,
        global_skills_dir: Path | str | None = None,
    ) -> None:
        if data_dir is None:
            data_dir = Path(__file__).resolve().parent.parent / "data"
        self.data_dir = Path(data_dir).expanduser().resolve(strict=False)
        if projects_dir is None:
            projects_dir = Path.home() / ".gemini" / "config" / "projects"
        self.projects_dir = Path(projects_dir).expanduser().resolve(strict=False)
        if global_skills_dir is None:
            self.global_skills_dir = self.builtin_default_root()
        else:
            self.global_skills_dir = Path(global_skills_dir).expanduser().resolve(strict=False)
        self.settings_path = self.data_dir / "settings.json"
        self._lock = threading.RLock()
        self._scan_cache: tuple[tuple[Any, ...], dict[str, Any]] | None = None
        self._settings_cache: tuple[tuple[int, int], dict[str, Any]] | None = None
        self._dir_map_cache: collections.OrderedDict[str, tuple[tuple[Any, ...], dict[str, Any]]] = (
            collections.OrderedDict()
        )
        self._projects_meta_cache: tuple[tuple[Any, ...], list[dict[str, Any]]] | None = None

    @staticmethod
    def is_global_workspace(workspace_path: str | None) -> bool:
        """Return True when workspace_path refers to the virtual global scope."""
        return isinstance(workspace_path, str) and workspace_path.strip() == GLOBAL_WORKSPACE_ID

    @staticmethod
    def builtin_default_root() -> Path:
        """Return default ~/.gemini/config/skills directory path."""
        return (Path.home() / ".gemini" / "config" / "skills").resolve(strict=False)

    def _normalize_settings_payload(self, raw: dict[str, Any], *, strict: bool) -> dict[str, Any]:
        """Validate and deduplicate settings payload for load (permissive) or save (strict)."""
        default_root_raw = raw.get("default_root")
        if strict:
            default_root = str(validate_dir_path(default_root_raw))
        else:
            try:
                default_root = (
                    str(validate_dir_path(default_root_raw))
                    if isinstance(default_root_raw, str)
                    else str(self.builtin_default_root())
                )
            except ValueError:
                default_root = str(self.builtin_default_root())

        seen_keys = {_norm_key(default_root)}
        extra_roots: list[str] = []
        raw_extra = raw.get("extra_roots", [])
        if isinstance(raw_extra, list):
            for item in raw_extra:
                if not isinstance(item, str):
                    if strict:
                        validate_dir_path(item)
                    continue
                try:
                    resolved = validate_dir_path(item)
                except ValueError:
                    if strict:
                        raise
                    continue
                key = _norm_key(resolved)
                if key not in seen_keys:
                    seen_keys.add(key)
                    extra_roots.append(str(resolved))

        recent_workspaces: list[str] = []
        seen_ws: set[str] = set()
        raw_recent = raw.get("recent_workspaces", [])
        if isinstance(raw_recent, list):
            for ws in raw_recent:
                if not isinstance(ws, str):
                    continue
                try:
                    resolved_ws = validate_dir_path(ws, must_exist=strict)
                except ValueError:
                    continue
                ws_key = _norm_key(resolved_ws)
                if ws_key not in seen_ws and (strict or _safe_is_dir(resolved_ws)):
                    seen_ws.add(ws_key)
                    recent_workspaces.append(str(resolved_ws))

        return {
            "default_root": default_root,
            "extra_roots": extra_roots,
            "recent_workspaces": recent_workspaces[:10],
        }

    def load_settings(self) -> dict[str, Any]:
        """Load persisted settings, falling back safely to defaults."""
        with self._lock:
            try:
                st = self.settings_path.stat()
                sig = (st.st_mtime_ns, st.st_size) if stat.S_ISREG(st.st_mode) else (-1, 0)
            except OSError:
                sig = (-1, 0)
            if self._settings_cache and self._settings_cache[0] == sig:
                cached = self._settings_cache[1]
                live_recent = [w for w in cached["recent_workspaces"] if _safe_is_dir(Path(w))]
                return {
                    "default_root": cached["default_root"],
                    "extra_roots": list(cached["extra_roots"]),
                    "recent_workspaces": live_recent,
                }

            raw = _read_json_dict(self.settings_path)
            result_settings = self._normalize_settings_payload(raw, strict=False)
            self._settings_cache = (sig, result_settings)
            return {
                "default_root": result_settings["default_root"],
                "extra_roots": list(result_settings["extra_roots"]),
                "recent_workspaces": list(result_settings["recent_workspaces"]),
            }

    def save_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Persist validated settings atomically and invalidate scan cache."""
        with self._lock:
            clean = self._normalize_settings_payload(settings, strict=True)
            _atomic_write_json(self.settings_path, clean)
            self._settings_cache = None
            self._scan_cache = None
            return {
                "default_root": clean["default_root"],
                "extra_roots": list(clean["extra_roots"]),
                "recent_workspaces": list(clean["recent_workspaces"]),
            }

    def record_workspace(self, workspace_path: str | None) -> str | None:
        """Validate and remember a workspace path in recent_workspaces."""
        if not workspace_path or not isinstance(workspace_path, str):
            return None
        try:
            ws = validate_dir_path(workspace_path, must_exist=True)
        except ValueError:
            return None

        with self._lock:
            settings = self.load_settings()
            ws_str = str(ws)
            ws_key = _norm_key(ws)
            # Skip disk write if workspace is already the most recent entry.
            if settings["recent_workspaces"] and _norm_key(settings["recent_workspaces"][0]) == ws_key:
                return ws_str
            filtered = [w for w in settings["recent_workspaces"] if _norm_key(w) != ws_key]
            settings["recent_workspaces"] = [ws_str, *filtered][:10]
            _atomic_write_json(self.settings_path, settings)
            self._settings_cache = None
            return ws_str

    def update_roots(
        self,
        *,
        action: str,
        path: str | None = None,
    ) -> dict[str, Any]:
        """Update default_root or extra_roots based on action."""
        with self._lock:
            settings = self.load_settings()
            if action == "set_default":
                if not path:
                    raise ValueError("Missing path for set_default.")
                resolved = validate_dir_path(path)
                new_default = str(resolved)
                default_key = _norm_key(resolved)
                settings["default_root"] = new_default
                settings["extra_roots"] = [r for r in settings["extra_roots"] if _norm_key(r) != default_key]
            elif action == "reset_default":
                new_default = str(self.builtin_default_root())
                default_key = _norm_key(new_default)
                settings["default_root"] = new_default
                settings["extra_roots"] = [r for r in settings["extra_roots"] if _norm_key(r) != default_key]
            elif action == "add_extra":
                if not path:
                    raise ValueError("Missing path for add_extra.")
                resolved = validate_dir_path(path, must_exist=True)
                key = _norm_key(resolved)
                if key == _norm_key(settings["default_root"]):
                    return self.save_settings(settings)
                if all(_norm_key(r) != key for r in settings["extra_roots"]):
                    settings["extra_roots"].append(str(resolved))
            elif action == "remove_extra":
                if not path:
                    raise ValueError("Missing path for remove_extra.")
                key = _norm_key(validate_dir_path(path))
                settings["extra_roots"] = [r for r in settings["extra_roots"] if _norm_key(r) != key]
            else:
                raise ValueError(f"Unsupported root action: {action}")
            return self.save_settings(settings)

    @staticmethod
    def _clone_skill_dict(sk: dict[str, Any]) -> dict[str, Any]:
        """Return a copy of a skill dict isolating nested lists/dicts from cache mutation."""
        cloned = dict(sk)
        if "direct_dependencies" in sk:
            cloned["direct_dependencies"] = list(sk["direct_dependencies"])
        if "dependencies" in sk:
            cloned["dependencies"] = [dict(d) for d in sk["dependencies"]]
        return cloned

    def _compute_signature(self, roots: list[Path]) -> tuple[Any, ...]:
        """Build a recursive mtime/size/count signature up to MAX_SCAN_DEPTH using scandir metadata."""
        sig: list[tuple[str, int, int, int, int, int]] = []
        for root in roots:
            if not _safe_is_dir(root):
                sig.append((str(root), -1, 0, 0, 0, 0))
                continue
            try:
                st = root.stat()
                max_mtime = st.st_mtime_ns
                sum_mix = st.st_mtime_ns & 0xFFFFFFFFFFFFFFFF
                xor_mix = st.st_mtime_ns
                dir_count = 0
                file_count = 0
                stack: list[tuple[str, int]] = [(str(root), 0)]
                while stack:
                    cur_path, depth = stack.pop()
                    sub_dirs: list[str] = []
                    has_skill_md = False
                    can_descend = depth < MAX_SCAN_DEPTH
                    try:
                        with os.scandir(cur_path) as it:
                            for entry in it:
                                name = entry.name
                                if depth > 0 and (name == "SKILL.md" or name == "manifest.yaml"):
                                    try:
                                        if entry.is_file(follow_symlinks=True):
                                            file_count += 1
                                            fst = entry.stat(follow_symlinks=True)
                                            if fst.st_mtime_ns > max_mtime:
                                                max_mtime = fst.st_mtime_ns
                                            path_tag = zlib.crc32(entry.path.encode("utf-8", "surrogatepass"))
                                            mix = (
                                                fst.st_mtime_ns ^ (fst.st_size << 17) ^ (path_tag << 33)
                                            ) & 0xFFFFFFFFFFFFFFFF
                                            sum_mix = (sum_mix + mix) & 0xFFFFFFFFFFFFFFFF
                                            xor_mix ^= mix
                                            if name == "SKILL.md":
                                                has_skill_md = True
                                    except OSError:
                                        pass
                                    continue

                                if name.startswith(".") or name in SKIP_DIRS:
                                    continue
                                try:
                                    if not _entry_is_real_dir(entry):
                                        continue
                                    dir_count += 1
                                    if can_descend and not has_skill_md:
                                        est = entry.stat(follow_symlinks=False)
                                        if est.st_mtime_ns > max_mtime:
                                            max_mtime = est.st_mtime_ns
                                        path_tag = zlib.crc32(entry.path.encode("utf-8", "surrogatepass"))
                                        mix = (est.st_mtime_ns ^ (path_tag << 33)) & 0xFFFFFFFFFFFFFFFF
                                        sum_mix = (sum_mix + mix) & 0xFFFFFFFFFFFFFFFF
                                        xor_mix ^= mix
                                        sub_dirs.append(entry.path)
                                except OSError:
                                    continue
                    except OSError:
                        continue

                    if can_descend and not has_skill_md:
                        for sub in sub_dirs:
                            stack.append((sub, depth + 1))
                sig.append((str(root), max_mtime, sum_mix, xor_mix, dir_count, file_count))
            except OSError:
                sig.append((str(root), -2, 0, 0, 0, 0))
        return tuple(sig)

    def scan_skills(self, force_refresh: bool = False) -> dict[str, Any]:
        """Discover all skills across default_root and extra_roots."""
        t0 = time.perf_counter()
        with self._lock:
            settings = self.load_settings()
            raw_roots = [settings["default_root"], *settings["extra_roots"]]
            root_paths = [Path(r) for r in raw_roots]

            if not force_refresh and self._scan_cache is not None:
                signature = self._compute_signature(root_paths)
                if self._scan_cache[0] == signature:
                    src = self._scan_cache[1]
                    return {
                        "roots": [dict(r) for r in src["roots"]],
                        "skills": [self._clone_skill_dict(s) for s in src["skills"]],
                        "scan_ms": round((time.perf_counter() - t0) * 1000, 2),
                        "cached": True,
                    }

            skills: list[dict[str, Any]] = []
            seen_skill_dirs: set[str] = set()
            roots_info: list[dict[str, Any]] = []

            for idx, root_path in enumerate(root_paths):
                exists = _safe_is_dir(root_path)
                before_count = len(skills)
                if exists:
                    try:
                        root_resolved = root_path.resolve(strict=False)
                    except OSError:
                        root_resolved = root_path
                    self._scan_root(root_resolved, root_resolved, 0, skills, seen_skill_dirs)
                roots_info.append({
                    "path": str(root_path),
                    "exists": exists,
                    "is_default": idx == 0,
                    "skill_count": len(skills) - before_count,
                })

            # Build lookup indexes and compute cycle-safe transitive prerequisites for all skills.
            by_parent_dir: dict[tuple[str, str], dict[str, Any]] = {}
            by_parent_name: dict[tuple[str, str], dict[str, Any]] = {}
            by_global_dir: dict[str, dict[str, Any]] = {}
            by_global_name: dict[str, dict[str, Any]] = {}

            for sk in skills:
                p_key = _fast_norm_resolved(sk["parent_dir"])
                d_key = sk["dir_name"].lower()
                n_key = sk["name"].lower()
                by_parent_dir.setdefault((p_key, d_key), sk)
                by_parent_name.setdefault((p_key, n_key), sk)
                by_global_dir.setdefault(d_key, sk)
                by_global_name.setdefault(n_key, sk)

            direct_map: dict[str, list[dict[str, Any]]] = {}
            for sk in skills:
                p_key = _fast_norm_resolved(sk["parent_dir"])
                direct: list[dict[str, Any]] = []
                seen_dep_ids: set[str] = {sk["id"]}

                for ref in sk.pop("_relative_refs", []):
                    target = by_parent_dir.get((p_key, ref.lower()))
                    if target and target["id"] not in seen_dep_ids:
                        seen_dep_ids.add(target["id"])
                        direct.append(target)

                for dep_tok in sk.pop("_declared_deps", []):
                    tok_l = dep_tok.lower()
                    target = (
                        by_parent_dir.get((p_key, tok_l))
                        or by_parent_name.get((p_key, tok_l))
                        or by_global_dir.get(tok_l)
                        or by_global_name.get(tok_l)
                    )
                    if target and target["id"] not in seen_dep_ids:
                        seen_dep_ids.add(target["id"])
                        direct.append(target)

                direct_map[sk["id"]] = direct

            for sk in skills:
                closure: list[dict[str, Any]] = []
                visited: set[str] = {sk["id"]}
                queue = collections.deque(direct_map.get(sk["id"], []))
                while queue:
                    dep = queue.popleft()
                    if dep["id"] in visited:
                        continue
                    visited.add(dep["id"])
                    closure.append({
                        "id": dep["id"],
                        "name": dep["name"],
                        "dir_name": dep["dir_name"],
                        "parent_dir": dep["parent_dir"],
                        "skill_path": dep["skill_path"],
                        "skill_md_path": dep["skill_md_path"],
                    })
                    queue.extend(direct_map.get(dep["id"], []))

                closure.sort(key=lambda d: (d["name"].lower(), d["dir_name"].lower()))
                sk["direct_dependencies"] = [d["id"] for d in direct_map.get(sk["id"], [])]
                sk["dependencies"] = closure

            skills.sort(key=lambda s: (s["group"].lower(), s["name"].lower(), s["dir_name"].lower()))

            result = {
                "roots": roots_info,
                "skills": skills,
                "scan_ms": round((time.perf_counter() - t0) * 1000, 2),
                "cached": False,
            }
            # Recompute signature after scanning (Windows Defender / atime updates can bump dir mtime during first read).
            post_signature = self._compute_signature(root_paths)
            self._scan_cache = (
                post_signature,
                {
                    "roots": [dict(r) for r in roots_info],
                    "skills": [self._clone_skill_dict(s) for s in skills],
                    "scan_ms": result["scan_ms"],
                    "cached": False,
                },
            )
            return result

    def _scan_root(
        self,
        root_resolved: Path,
        current_dir: Path,
        depth: int,
        out: list[dict[str, Any]],
        seen_dirs: set[str],
    ) -> None:
        """Recursively scan up to MAX_SCAN_DEPTH, stopping descent at SKILL.md folders."""
        try:
            entries = sorted(os.scandir(current_dir), key=lambda e: e.name.lower())
        except OSError:
            return

        for entry in entries:
            if entry.name.startswith(".") or entry.name in SKIP_DIRS:
                continue
            try:
                if not _entry_is_real_dir(entry):
                    continue
            except OSError:
                continue

            try:
                sub_path = Path(entry.path).resolve(strict=False)
            except OSError:
                continue
            skill_md = sub_path / "SKILL.md"
            if _safe_is_file(skill_md):
                try:
                    raw_text = _read_text_capped(skill_md, MAX_SKILL_FILE_BYTES)
                except OSError:
                    continue
                if _parse_managed_proxy_text(raw_text) is not None:
                    continue
                sub_str = str(sub_path)
                key = _fast_norm_resolved(sub_str)
                if key in seen_dirs:
                    continue
                seen_dirs.add(key)

                meta = parse_skill_metadata(sub_path, raw_text=raw_text)
                parent_dir = sub_path.parent
                parent_posix = parent_dir.as_posix()
                group = _resolve_skill_group(root_resolved, sub_path)

                skill_id = f"{parent_posix}::{sub_path.name}"
                out.append({
                    "id": skill_id,
                    "name": meta["name"],
                    "dir_name": sub_path.name,
                    "description": meta["description"],
                    "group": group,
                    "root_path": str(root_resolved),
                    "parent_dir": str(parent_dir),
                    "parent_posix": parent_posix,
                    "skill_path": sub_str,
                    "skill_md_path": str(skill_md),
                    "_declared_deps": meta["declared_deps"],
                    "_relative_refs": meta["relative_refs"],
                })
                # Do NOT recurse into sub_path: internal roles/tools SKILL.md stay encapsulated.
                continue

            if depth + 1 < MAX_SCAN_DEPTH:
                self._scan_root(root_resolved, sub_path, depth + 1, out, seen_dirs)

    def _get_project_paths(self, workspace_path: str) -> tuple[Path, Path, Path]:
        ws = validate_dir_path(workspace_path, must_exist=True)
        agents_dir = ws / ".agents"
        return ws, agents_dir / "skills", agents_dir / "skills.json"

    def _get_target_paths(self, workspace_path: str) -> tuple[bool, Path, Path, Path | None]:
        """Resolve (is_global, target_root, skills_dir, legacy_cfg_path) for project or global scope."""
        if self.is_global_workspace(workspace_path):
            gsd = self.global_skills_dir
            try:
                if gsd.exists() and not gsd.is_dir():
                    raise ValueError(f"Global skills path is not a directory: {gsd}")
            except OSError as exc:
                raise ValueError(f"Global skills directory is not accessible: {gsd}") from exc
            return True, gsd, gsd, None
        ws, skills_dir, cfg_path = self._get_project_paths(workspace_path)
        return False, ws, skills_dir, cfg_path

    def _skills_dir_signature(self, skills_dir: Path, legacy_cfg_path: Path | None = None) -> tuple[Any, ...]:
        """Lightweight mtime/count signature for a project or global skills directory."""
        legacy_sig = (-1, 0)
        if legacy_cfg_path is not None:
            try:
                lst = legacy_cfg_path.stat()
                if stat.S_ISREG(lst.st_mode):
                    legacy_sig = (lst.st_mtime_ns, lst.st_size)
            except OSError:
                pass
        if not _safe_is_dir(skills_dir):
            return (str(skills_dir), False, 0, 0, 0, 0, legacy_sig)
        try:
            st = skills_dir.stat()
            child_max_ns = 0
            child_count = 0
            sum_mix = 0
            with os.scandir(skills_dir) as it:
                for entry in it:
                    try:
                        if not _entry_is_real_dir(entry):
                            continue
                        child_count += 1
                        est = entry.stat(follow_symlinks=False)
                        if est.st_mtime_ns > child_max_ns:
                            child_max_ns = est.st_mtime_ns
                        mix = (est.st_mtime_ns ^ zlib.crc32(entry.name.encode("utf-8", "surrogatepass"))) & 0xFFFFFFFFFFFFFFFF
                        sum_mix = (sum_mix + mix) & 0xFFFFFFFFFFFFFFFF
                        sk_md = Path(entry.path) / "SKILL.md"
                        if _safe_is_file(sk_md):
                            mst = sk_md.lstat()
                            if mst.st_mtime_ns > child_max_ns:
                                child_max_ns = mst.st_mtime_ns
                            m_mix = (mst.st_mtime_ns ^ (mst.st_size << 17)) & 0xFFFFFFFFFFFFFFFF
                            sum_mix = (sum_mix + m_mix) & 0xFFFFFFFFFFFFFFFF
                    except OSError:
                        pass
            return (str(skills_dir), True, st.st_mtime_ns, child_count, child_max_ns, sum_mix, legacy_sig)
        except OSError:
            return (str(skills_dir), False, 0, 0, 0, 0, legacy_sig)

    def _global_dir_signature(self) -> tuple[Any, ...]:
        """Lightweight mtime/count signature for global_skills_dir to avoid redundant rescans."""
        return self._skills_dir_signature(self.global_skills_dir, None)

    @staticmethod
    def _clone_dir_map_result(src: dict[str, Any]) -> dict[str, Any]:
        return {
            **src,
            "enabled_keys": set(src["enabled_keys"]),
            "managed_proxy_dirs": dict(src["managed_proxy_dirs"]),
            "native_skill_paths": set(src["native_skill_paths"]),
            "native_skill_dirs": list(src.get("native_skill_dirs", [])),
        }

    def _invalidate_dir_map_cache(self, cache_key: str) -> None:
        self._dir_map_cache.pop(cache_key, None)

    def get_project_enabled_map(self, workspace_path: str | None) -> dict[str, Any]:
        """Scan project or global skills dir for managed proxies (and native global skills)."""
        with self._lock:
            if workspace_path is not None and not isinstance(workspace_path, str):
                return {
                    "valid": False,
                    "is_global": False,
                    "workspace": "",
                    "display_path": "",
                    "error": "workspace_path must be a string",
                    "enabled_keys": set(),
                    "managed_proxy_dirs": {},
                    "native_skill_paths": set(),
                    "native_skill_dirs": [],
                    "config_exists": False,
                }
            if not workspace_path:
                return {
                    "valid": False,
                    "is_global": False,
                    "workspace": None,
                    "display_path": "",
                    "enabled_keys": set(),
                    "managed_proxy_dirs": {},
                    "native_skill_paths": set(),
                    "native_skill_dirs": [],
                    "config_exists": False,
                }
            is_global_ws = self.is_global_workspace(workspace_path)
            try:
                is_global, ws, skills_dir, legacy_cfg_path = self._get_target_paths(workspace_path)
            except ValueError as exc:
                return {
                    "valid": False,
                    "is_global": is_global_ws,
                    "workspace": GLOBAL_WORKSPACE_ID if is_global_ws else workspace_path,
                    "display_path": str(self.global_skills_dir) if is_global_ws else workspace_path,
                    "error": str(exc),
                    "enabled_keys": set(),
                    "managed_proxy_dirs": {},
                    "native_skill_paths": set(),
                    "native_skill_dirs": [],
                    "config_exists": False,
                }

            cache_key = GLOBAL_WORKSPACE_ID if is_global else _fast_norm_resolved(str(ws))
            sig = self._skills_dir_signature(skills_dir, legacy_cfg_path)
            cached_entry = self._dir_map_cache.get(cache_key)
            if cached_entry is not None and cached_entry[0] == sig:
                self._dir_map_cache.move_to_end(cache_key)
                return self._clone_dir_map_result(cached_entry[1])

            enabled_keys: set[tuple[str, str]] = set()
            managed_proxy_dirs: dict[tuple[str, str], Path] = {}
            native_skill_paths: set[str] = set()
            native_skill_dirs: list[str] = []

            for sk_dir, parsed, has_md in _iter_managed_proxies(skills_dir):
                if parsed is not None:
                    enabled_keys.add(parsed)
                    managed_proxy_dirs[parsed] = sk_dir
                elif is_global and has_md:
                    native_skill_paths.add(_fast_norm_resolved(str(sk_dir)))
                    native_skill_dirs.append(str(sk_dir))

            native_skill_dirs.sort(key=lambda p: p.lower())
            config_exists = (
                bool(managed_proxy_dirs)
                if is_global
                else (bool(managed_proxy_dirs) or (legacy_cfg_path is not None and _safe_is_file(legacy_cfg_path)))
            )
            result = {
                "valid": True,
                "is_global": is_global,
                "workspace": GLOBAL_WORKSPACE_ID if is_global else str(ws),
                "display_path": str(ws),
                "skills_dir": str(skills_dir),
                "config_exists": config_exists,
                "enabled_keys": enabled_keys,
                "managed_proxy_dirs": managed_proxy_dirs,
                "native_skill_paths": native_skill_paths,
                "native_skill_dirs": native_skill_dirs,
            }
            self._dir_map_cache[cache_key] = (sig, self._clone_dir_map_result(result))
            self._dir_map_cache.move_to_end(cache_key)
            while len(self._dir_map_cache) > _WORKSPACE_MAP_CACHE_MAX:
                self._dir_map_cache.popitem(last=False)
            return result

    def _projects_dir_signature(self) -> tuple[Any, ...]:
        """Lightweight mtime/size signature for projects_dir/*.json."""
        if not _safe_is_dir(self.projects_dir):
            return (str(self.projects_dir), False, 0, 0, 0, 0)
        try:
            st = self.projects_dir.stat()
            file_count = 0
            max_mtime = 0
            sum_mix = 0
            with os.scandir(self.projects_dir) as it:
                for entry in it:
                    if not entry.name.lower().endswith(".json"):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=True):
                            continue
                        fst = entry.stat(follow_symlinks=True)
                        file_count += 1
                        if fst.st_mtime_ns > max_mtime:
                            max_mtime = fst.st_mtime_ns
                        mix = (
                            fst.st_mtime_ns
                            ^ (fst.st_size << 17)
                            ^ (zlib.crc32(entry.name.encode("utf-8", "surrogatepass")) << 33)
                        ) & 0xFFFFFFFFFFFFFFFF
                        sum_mix = (sum_mix + mix) & 0xFFFFFFFFFFFFFFFF
                    except OSError:
                        continue
            return (str(self.projects_dir), True, st.st_mtime_ns, file_count, max_mtime, sum_mix)
        except OSError:
            return (str(self.projects_dir), False, 0, 0, 0, 0)

    def _load_antigravity_project_entries_unlocked(self) -> list[dict[str, str]]:
        """Load and cache parsed Antigravity project metadata entries from projects_dir/*.json."""
        sig = self._projects_dir_signature()
        if self._projects_meta_cache is not None and self._projects_meta_cache[0] == sig:
            return [dict(item) for item in self._projects_meta_cache[1]]

        entries: list[dict[str, str]] = []
        seen_keys: set[str] = set()
        if _safe_is_dir(self.projects_dir):
            try:
                files = sorted(self.projects_dir.glob("*.json"), key=lambda p: p.name.lower())
            except OSError:
                files = []

            for cfg_file in files:
                data = _read_json_dict(cfg_file)
                if not data or "sidecar" in data:
                    continue
                proj_res = data.get("projectResources")
                if not isinstance(proj_res, dict):
                    continue
                resources = proj_res.get("resources")
                if not isinstance(resources, list) or not resources:
                    continue

                valid_paths: list[Path] = []
                for res in resources:
                    if not isinstance(res, dict):
                        continue
                    folder_uri = res.get("folderUri")
                    if not isinstance(folder_uri, str):
                        continue
                    parsed_path = _folder_uri_to_path(folder_uri)
                    if parsed_path is not None:
                        valid_paths.append(parsed_path)

                if not valid_paths:
                    continue

                base_name = str(data.get("name") or "").strip()
                project_id = str(data.get("id") or cfg_file.stem)
                multi = len(valid_paths) > 1
                for folder_path in valid_paths:
                    key = _norm_key(folder_path)
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)

                    display_name = base_name or folder_path.name or str(folder_path)
                    if multi and base_name and folder_path.name and folder_path.name.lower() != base_name.lower():
                        display_name = f"{base_name} ({folder_path.name})"
                    entries.append({
                        "name": display_name,
                        "path": str(folder_path),
                        "norm_key": key,
                        "project_id": project_id,
                    })

        self._projects_meta_cache = (sig, [dict(item) for item in entries])
        return entries

    def discover_projects(self) -> list[dict[str, Any]]:
        """Discover existing Antigravity projects and merge recent workspace paths."""
        with self._lock:
            return self._discover_projects_unlocked()

    def _discover_projects_unlocked(self) -> list[dict[str, Any]]:
        projects: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        for entry in self._load_antigravity_project_entries_unlocked():
            key = entry["norm_key"]
            if key in seen_keys:
                continue
            seen_keys.add(key)
            folder_path = Path(entry["path"])
            exists, inaccessible = _check_dir_access(folder_path)
            projects.append({
                "name": entry["name"],
                "path": entry["path"],
                "exists": exists,
                "inaccessible": inaccessible,
                "source": "antigravity",
                "project_id": entry["project_id"],
                "enabled_count": None,
            })

        settings = self.load_settings()
        recent_items: list[dict[str, Any]] = []
        for ws in settings["recent_workspaces"]:
            key = _norm_key(ws)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            ws_path = Path(ws)
            exists, inaccessible = _check_dir_access(ws_path)
            recent_items.append({
                "name": ws_path.name or str(ws_path),
                "path": str(ws_path),
                "exists": exists,
                "inaccessible": inaccessible,
                "source": "recent",
                "project_id": "",
                "enabled_count": None,
            })

        projects.sort(key=lambda p: (p["name"].lower(), p["path"].lower()))
        recent_items.sort(key=lambda p: (p["name"].lower(), p["path"].lower()))
        return [*projects, *recent_items]

    def _list_native_global_skills(
        self,
        seen_norms: set[str],
        global_map: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Collect unmanaged native skills located directly inside global_skills_dir."""
        g_map = global_map if global_map is not None else self.get_project_enabled_map(GLOBAL_WORKSPACE_ID)
        items: list[dict[str, Any]] = []
        for native_dir_str in g_map.get("native_skill_dirs", []):
            native_norm = _fast_norm_resolved(native_dir_str)
            if native_norm in seen_norms:
                continue
            native_dir = Path(native_dir_str)
            skill_md = native_dir / "SKILL.md"
            if not _safe_is_file(skill_md):
                continue
            meta = parse_skill_metadata(native_dir)
            parent_dir = native_dir.parent
            parent_posix = parent_dir.as_posix()
            items.append({
                "id": f"{parent_posix}::{native_dir.name}",
                "name": meta["name"],
                "dir_name": native_dir.name,
                "description": meta["description"],
                "group": "原生全局",
                "root_path": str(self.global_skills_dir),
                "parent_dir": str(parent_dir),
                "parent_posix": parent_posix,
                "skill_path": str(native_dir),
                "skill_md_path": str(skill_md),
                "direct_dependencies": [],
                "dependencies": [],
                "native_global": True,
                "enabled": True,
            })
            seen_norms.add(native_norm)
        return items

    def get_state(self, workspace_path: str | None = None, *, force_refresh: bool = False) -> dict[str, Any]:
        """Return combined roots, skills, discovered projects, global target, and enabled flags."""
        if workspace_path is not None and not isinstance(workspace_path, str):
            raise ValueError("workspace_path must be a string.")
        with self._lock:
            if force_refresh:
                self._projects_meta_cache = None
                self._dir_map_cache.clear()
            if self.is_global_workspace(workspace_path):
                workspace_path = GLOBAL_WORKSPACE_ID
            elif workspace_path:
                recorded = self.record_workspace(workspace_path)
                if recorded:
                    workspace_path = recorded

            settings = self.load_settings()
            projects = self._discover_projects_unlocked()
            if not workspace_path:
                if settings["recent_workspaces"]:
                    workspace_path = settings["recent_workspaces"][0]
                else:
                    for proj in projects:
                        if proj["exists"]:
                            workspace_path = proj["path"]
                            break
                if not workspace_path:
                    workspace_path = GLOBAL_WORKSPACE_ID

            scan_data = self.scan_skills(force_refresh=force_refresh)
            proj_info = self.get_project_enabled_map(workspace_path)
            is_global = bool(proj_info.get("is_global"))
            enabled_keys: set[tuple[str, str]] = proj_info["enabled_keys"]
            native_skill_paths: set[str] = proj_info.get("native_skill_paths", set())

            global_map = proj_info if is_global else self.get_project_enabled_map(GLOBAL_WORKSPACE_ID)
            g_enabled_keys: set[tuple[str, str]] = global_map["enabled_keys"]
            g_native_paths: set[str] = global_map.get("native_skill_paths", set())

            enriched_skills: list[dict[str, Any]] = []
            seen_skill_norms: set[str] = set()
            enabled_count = 0
            for sk in scan_data["skills"]:
                loc_key = (_fast_norm_resolved(sk["parent_dir"]), _norm_dir_name(sk["dir_name"]))
                skill_norm = _fast_norm_resolved(sk["skill_path"])
                seen_skill_norms.add(skill_norm)

                is_managed = loc_key in enabled_keys
                is_native_global = is_global and (skill_norm in native_skill_paths)
                is_enabled = bool(is_managed or is_native_global)
                if is_enabled:
                    enabled_count += 1
                item = self._clone_skill_dict(sk)
                item["native_global"] = is_native_global
                item["enabled"] = is_enabled
                enriched_skills.append(item)

            # In Global mode, also surface native global skills even when global_skills_dir is not in configured roots.
            if is_global:
                native_items = self._list_native_global_skills(seen_skill_norms, global_map=proj_info)
                if native_items:
                    enriched_skills.extend(native_items)
                    enabled_count += len(native_items)
                    enriched_skills.sort(key=lambda s: (s["group"].lower(), s["name"].lower(), s["dir_name"].lower()))

            if not is_global and proj_info.get("valid") and proj_info.get("workspace"):
                active_ws_key = _fast_norm_resolved(proj_info["workspace"])
                for proj in projects:
                    if _norm_key(proj["path"]) == active_ws_key:
                        proj["enabled_count"] = enabled_count
                        break

            global_managed_count = len(g_enabled_keys)
            global_native_count = len(g_native_paths)
            global_enabled_count = global_managed_count + global_native_count

            global_target = {
                "id": GLOBAL_WORKSPACE_ID,
                "name": "全局",
                "path": GLOBAL_WORKSPACE_ID,
                "display_path": str(self.global_skills_dir),
                "exists": _safe_is_dir(self.global_skills_dir),
                "valid": bool(global_map.get("valid")),
                "enabled_count": global_enabled_count,
                "managed_count": global_managed_count,
                "native_count": global_native_count,
                "config_exists": bool(global_map.get("config_exists")),
            }

            return {
                "default_root": settings["default_root"],
                "builtin_default_root": str(self.builtin_default_root()),
                "extra_roots": settings["extra_roots"],
                "recent_workspaces": settings["recent_workspaces"],
                "projects": projects,
                "global_target": global_target,
                "workspace": {
                    "path": proj_info.get("workspace") or "",
                    "display_path": proj_info.get("display_path") or "",
                    "is_global": is_global,
                    "valid": bool(proj_info.get("valid")),
                    "config_exists": bool(proj_info.get("config_exists")),
                    "error": proj_info.get("error", ""),
                    "enabled_count": global_enabled_count if is_global else enabled_count,
                    "managed_count": global_managed_count if is_global else enabled_count,
                    "native_count": global_native_count if is_global else 0,
                },
                "roots": scan_data["roots"],
                "skills": enriched_skills,
                "scan_ms": scan_data["scan_ms"],
                "cached": scan_data["cached"],
            }

    def set_project_skill(
        self,
        workspace_path: str,
        parent_dir: str,
        dir_name: str,
        enabled: bool,
        *,
        auto_link: bool | None = None,
        include_shared: bool | None = None,
    ) -> dict[str, Any]:
        """Toggle one skill for the given workspace via managed proxy SKILL.md under .agents/skills/."""
        resolved_auto_link = auto_link if auto_link is not None else (include_shared if include_shared is not None else True)
        return self.batch_set_project_skills(
            workspace_path,
            [{"parent_dir": parent_dir, "dir_name": dir_name, "enabled": enabled}],
            auto_link=resolved_auto_link,
        )

    def _expand_toggle_ops(
        self,
        items: list[dict[str, Any]],
        resolved_auto_link: bool,
        skill_by_loc: dict[tuple[str, str], dict[str, Any]],
    ) -> tuple[list[tuple[Path, str, bool, bool]], set[tuple[str, str]]]:
        """Validate items, apply last-write-wins per skill, and expand auto-link dependencies."""
        explicit_ops: dict[tuple[str, str], tuple[Path, str, bool]] = {}
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("Each toggle item must be an object.")
            raw_parent = item.get("parent_dir", "")
            dir_name = _validate_dir_name(item.get("dir_name"))
            enabled = bool(item.get("enabled"))
            parent_path = validate_dir_path(raw_parent, must_exist=enabled)
            source_dir = _ensure_child_path(parent_path, dir_name)
            if enabled:
                target_skill_md = source_dir / "SKILL.md"
                if not _safe_is_file(target_skill_md):
                    raise ValueError(f"Skill entry does not exist: {target_skill_md}")
            loc_key = (_fast_norm_resolved(str(parent_path)), _norm_dir_name(dir_name))
            if loc_key in explicit_ops:
                del explicit_ops[loc_key]
            explicit_ops[loc_key] = (parent_path, dir_name, enabled)

        has_enable = any(op[2] for op in explicit_ops.values())
        if has_enable and not skill_by_loc:
            for sk in self.scan_skills()["skills"]:
                skill_by_loc[(_fast_norm_resolved(sk["parent_dir"]), _norm_dir_name(sk["dir_name"]))] = sk

        expanded_ops: list[tuple[Path, str, bool, bool]] = []
        seen_keys: set[tuple[str, str]] = set()
        explicit_keys = set(explicit_ops.keys())

        for loc_key, (parent_path, dir_name, enabled) in explicit_ops.items():
            seen_keys.add(loc_key)
            expanded_ops.append((parent_path, dir_name, enabled, False))
            if enabled and resolved_auto_link:
                sk_meta = skill_by_loc.get(loc_key)
                if sk_meta:
                    for dep in sk_meta.get("dependencies", []):
                        dep_dir = _validate_dir_name(dep["dir_name"])
                        try:
                            dep_parent_path = validate_dir_path(dep["parent_dir"], must_exist=True)
                        except ValueError:
                            continue
                        dep_key = (_fast_norm_resolved(str(dep_parent_path)), _norm_dir_name(dep_dir))
                        if dep_key in explicit_ops:
                            continue
                        if dep_key not in seen_keys:
                            dep_md = _ensure_child_path(dep_parent_path, dep_dir) / "SKILL.md"
                            if _safe_is_file(dep_md):
                                seen_keys.add(dep_key)
                                expanded_ops.append((dep_parent_path, dep_dir, True, True))

        return expanded_ops, explicit_keys

    def _plan_toggle_ops(
        self,
        expanded_ops: list[tuple[Path, str, bool, bool]],
        explicit_keys: set[tuple[str, str]],
        skills_dir: Path,
        is_global: bool,
        managed_proxy_dirs: dict[tuple[str, str], Path],
        skill_by_loc: dict[tuple[str, str], dict[str, Any]],
    ) -> tuple[list[tuple[Path, Path, str, tuple[str, str], str, bool, bytes | None]], list[tuple[Path, bytes | None]]]:
        """Phase 1: Pre-validate proxy targets, guard unmanaged/symlinked paths, and render proxy contents."""
        _guard_skills_dir_not_linked(skills_dir, is_global)

        planned_writes: list[tuple[Path, Path, str, tuple[str, str], str, bool, bytes | None]] = []
        planned_deletes: list[tuple[Path, bytes | None]] = []
        for parent_path, dir_name, enabled, is_auto_dep in expanded_ops:
            parent_key = _fast_norm_resolved(str(parent_path))
            loc_key = (parent_key, _norm_dir_name(dir_name))

            if enabled:
                source_dir = _ensure_child_path(parent_path, dir_name)
                proxy_dir = _ensure_child_path(skills_dir, dir_name)
                proxy_md = proxy_dir / "SKILL.md"
                if is_global and _fast_norm_resolved(str(source_dir)) == _fast_norm_resolved(str(proxy_dir)):
                    if loc_key not in explicit_keys:
                        continue
                    raise ValueError("该 Skill 已原生位于全局目录中，默认全局生效，无需重复写入代理。")
                if _is_reparse_or_symlink(proxy_dir) or _is_reparse_or_symlink(proxy_md):
                    raise ValueError(f"Refusing to write proxy through symbolic link or junction: '{proxy_dir}'")

                prev_bytes: bytes | None = None
                if proxy_dir.exists():
                    existing_owner = _parse_managed_proxy(proxy_md)
                    if existing_owner is None:
                        if is_global and is_auto_dep and _safe_is_file(proxy_md):
                            continue
                        raise ValueError(
                            f"A user-authored skill already exists at '{proxy_dir}'; refusing to overwrite."
                        )
                    # Note: cross-root managed proxy collision (F-02) is intentionally left as overwrite-allowed.
                    if _safe_is_file(proxy_md):
                        prev_bytes = proxy_md.read_bytes()

                sk_info = skill_by_loc.get(loc_key)
                if sk_info:
                    sk_name = sk_info["name"]
                    sk_desc = sk_info["description"]
                    sk_deps = sk_info.get("dependencies", [])
                else:
                    meta = parse_skill_metadata(source_dir)
                    sk_name = meta["name"]
                    sk_desc = meta["description"]
                    sk_deps = []

                content = _render_proxy_skill_md(sk_name, sk_desc, parent_path, dir_name, sk_deps)
                planned_writes.append((proxy_dir, proxy_md, content, loc_key, sk_name, is_auto_dep, prev_bytes))
            else:
                target_dir = managed_proxy_dirs.get(loc_key)
                cand_dir = _ensure_child_path(skills_dir, dir_name)
                if is_global:
                    source_dir = _ensure_child_path(parent_path, dir_name)
                    if (
                        cand_dir.exists()
                        and _parse_managed_proxy(cand_dir / "SKILL.md") is None
                        and _fast_norm_resolved(str(source_dir)) == _fast_norm_resolved(str(cand_dir))
                    ):
                        raise ValueError("该 Skill 为原生全局目录中的文件，受保护不可通过开关关闭。")
                if target_dir is None and not _is_reparse_or_symlink(cand_dir):
                    parsed = _parse_managed_proxy(cand_dir / "SKILL.md")
                    if parsed == loc_key:
                        target_dir = cand_dir
                if target_dir is not None and _is_real_dir(target_dir):
                    target_md = target_dir / "SKILL.md"
                    del_backup = target_md.read_bytes() if _safe_is_file(target_md) else None
                    planned_deletes.append((target_dir, del_backup))

        return planned_writes, planned_deletes

    @staticmethod
    def _apply_toggle_ops(
        planned_writes: list[tuple[Path, Path, str, tuple[str, str], str, bool, bytes | None]],
        planned_deletes: list[tuple[Path, bytes | None]],
        existing_enabled: set[tuple[str, str]],
    ) -> list[str]:
        """Phase 2: Execute validated disk writes/deletes with rollback on unexpected I/O failure."""
        created_dirs: list[Path] = []
        overwritten_backups: list[tuple[Path, bytes]] = []
        deleted_backups: list[tuple[Path, bytes]] = []
        auto_linked_names: list[str] = []
        try:
            for proxy_dir, proxy_md, content, loc_key, sk_name, is_auto_dep, prev_bytes in planned_writes:
                existed_before = proxy_dir.exists()
                if not existed_before:
                    created_dirs.append(proxy_dir)
                _atomic_write_text(proxy_md, content)
                if existed_before and prev_bytes is not None:
                    overwritten_backups.append((proxy_md, prev_bytes))
                if is_auto_dep and loc_key not in existing_enabled:
                    auto_linked_names.append(sk_name)
                    existing_enabled.add(loc_key)

            written_keys = {_norm_key(p[0]) for p in planned_writes}
            for target_dir, del_backup in planned_deletes:
                if _norm_key(target_dir) in written_keys:
                    continue
                if _remove_managed_proxy_dir(target_dir, ignore_errors=False):
                    if del_backup is not None:
                        deleted_backups.append((target_dir / "SKILL.md", del_backup))
        except Exception:
            for md_path, del_bytes in reversed(deleted_backups):
                try:
                    _atomic_write_bytes(md_path, del_bytes)
                except OSError:
                    pass
            for md_path, prev_bytes in reversed(overwritten_backups):
                try:
                    _atomic_write_bytes(md_path, prev_bytes)
                except OSError:
                    pass
            for created in reversed(created_dirs):
                if _is_real_dir(created):
                    is_empty = False
                    try:
                        is_empty = not any(created.iterdir())
                    except OSError:
                        is_empty = False
                    if is_empty or _parse_managed_proxy(created / "SKILL.md") is not None:
                        _remove_managed_proxy_dir(created, ignore_errors=True)
            raise
        return auto_linked_names

    def batch_set_project_skills(
        self,
        workspace_path: str,
        items: list[dict[str, Any]],
        *,
        auto_link: bool | None = None,
        include_shared: bool | None = None,
    ) -> dict[str, Any]:
        """Atomically enable/disable skills via lightweight managed proxy SKILL.md files in .agents/skills/."""
        resolved_auto_link = auto_link if auto_link is not None else (include_shared if include_shared is not None else True)
        if not isinstance(items, list):
            raise ValueError("items must be a list of toggle specifications.")
        with self._lock:
            is_global, ws, skills_dir, _legacy_cfg = self._get_target_paths(workspace_path)
            if not is_global:
                self.record_workspace(str(ws))

            skill_by_loc: dict[tuple[str, str], dict[str, Any]] = {}
            expanded_ops, explicit_keys = self._expand_toggle_ops(items, resolved_auto_link, skill_by_loc)

            target_ws_id = GLOBAL_WORKSPACE_ID if is_global else str(ws)
            proj_map = self.get_project_enabled_map(target_ws_id)
            existing_enabled = proj_map["enabled_keys"]
            managed_proxy_dirs: dict[tuple[str, str], Path] = proj_map["managed_proxy_dirs"]

            planned_writes, planned_deletes = self._plan_toggle_ops(
                expanded_ops,
                explicit_keys,
                skills_dir,
                is_global,
                managed_proxy_dirs,
                skill_by_loc,
            )
            auto_linked_names = self._apply_toggle_ops(planned_writes, planned_deletes, existing_enabled)

            cache_key = GLOBAL_WORKSPACE_ID if is_global else _fast_norm_resolved(str(ws))
            self._invalidate_dir_map_cache(cache_key)
            if not is_global:
                self._cleanup_empty_agents_dirs(skills_dir)
                if planned_writes:
                    _ensure_git_exclude(ws)
                elif planned_deletes:
                    has_remaining = any(parsed is not None for _, parsed, _ in _iter_managed_proxies(skills_dir))
                    if not has_remaining:
                        _cleanup_git_exclude(ws)

            state = self.get_state(target_ws_id)
            state["auto_linked"] = auto_linked_names
            return state

    def clear_project_skills(self, workspace_path: str) -> dict[str, Any]:
        """Remove all managed proxy skills from target skills dir (and clean legacy project entries)."""
        with self._lock:
            is_global, ws, skills_dir, cfg_path = self._get_target_paths(workspace_path)
            _guard_skills_dir_not_linked(skills_dir, is_global)

            # 1. Remove only managed proxy SKILL.md (and rmdir if empty) inside target skills_dir
            for entry_dir, parsed, _ in _iter_managed_proxies(skills_dir):
                if parsed is not None:
                    _remove_managed_proxy_dir(entry_dir, ignore_errors=False)

            # 2. Clean any legacy agy-skill-manager entries from .agents/skills.json without touching user rules
            if not is_global and cfg_path is not None and _safe_is_file(cfg_path):
                parsed_cfg = _read_json_dict(cfg_path) or None

                if isinstance(parsed_cfg, dict):
                    scan_data = self.scan_skills()
                    managed_parents = {_fast_norm_resolved(sk["parent_dir"]) for sk in scan_data["skills"]}
                    for r in scan_data["roots"]:
                        managed_parents.add(_norm_key(r["path"]))

                    existing_entries = parsed_cfg.get("entries")
                    kept_entries: list[Any] = []
                    modified = False
                    if isinstance(existing_entries, list):
                        for entry in existing_entries:
                            if not isinstance(entry, dict):
                                kept_entries.append(entry)
                                continue
                            raw_p = entry.get("path")
                            norm_p: str | None = None
                            if isinstance(raw_p, str) and raw_p.strip() and "\x00" not in raw_p:
                                try:
                                    p_obj = Path(raw_p).expanduser()
                                    if not p_obj.is_absolute():
                                        p_obj = (ws / p_obj).resolve(strict=False)
                                    norm_p = _norm_key(p_obj)
                                except (OSError, ValueError, RuntimeError):
                                    norm_p = None
                            if norm_p is not None and norm_p in managed_parents:
                                extra_keys = set(entry.keys()) - {"path", "include_only"}
                                if extra_keys:
                                    if "include_only" in entry:
                                        pruned = dict(entry)
                                        pruned.pop("include_only", None)
                                        kept_entries.append(pruned)
                                        modified = True
                                    else:
                                        kept_entries.append(entry)
                                else:
                                    modified = True
                                continue
                            kept_entries.append(entry)

                    if modified:
                        new_cfg = dict(parsed_cfg)
                        if kept_entries:
                            new_cfg["entries"] = kept_entries
                        else:
                            new_cfg.pop("entries", None)

                        if new_cfg:
                            _atomic_write_json(cfg_path, new_cfg)
                        elif cfg_path.exists():
                            cfg_path.unlink()

            cache_key = GLOBAL_WORKSPACE_ID if is_global else _fast_norm_resolved(str(ws))
            self._invalidate_dir_map_cache(cache_key)
            if not is_global:
                self._cleanup_empty_agents_dirs(skills_dir)
                _cleanup_git_exclude(ws)
            return self.get_state(GLOBAL_WORKSPACE_ID if is_global else str(ws))

    @staticmethod
    def _cleanup_empty_agents_dirs(skills_dir: Path) -> None:
        """Delete empty .agents/skills and .agents directories if no files remain."""
        if _safe_is_dir(skills_dir):
            try:
                if not any(skills_dir.iterdir()):
                    skills_dir.rmdir()
            except OSError:
                pass
        agents_dir = skills_dir.parent
        if _safe_is_dir(agents_dir):
            try:
                if not any(agents_dir.iterdir()):
                    agents_dir.rmdir()
            except OSError:
                pass

    def build_skill_context(self, skill_ids: list[str], *, auto_link: bool = True) -> dict[str, Any]:
        """Generate compact model context text referencing selected SKILL.md paths."""
        if not isinstance(skill_ids, list) or not skill_ids:
            raise ValueError("skill_ids must be a non-empty list.")

        with self._lock:
            scan_data = self.scan_skills()
            by_id = {sk["id"]: sk for sk in scan_data["skills"]}
            seen_norms = {_fast_norm_resolved(sk["skill_path"]) for sk in scan_data["skills"]}
            for native_sk in self._list_native_global_skills(seen_norms):
                by_id.setdefault(native_sk["id"], native_sk)

        selected: list[dict[str, Any]] = []
        seen_selected: set[str] = set()
        for sid in skill_ids:
            if sid in by_id and sid not in seen_selected:
                seen_selected.add(sid)
                selected.append(by_id[sid])

        if not selected:
            raise ValueError("None of the requested skills were found.")

        if auto_link:
            for sk in list(selected):
                for dep in sk.get("dependencies", []):
                    dep_id = dep["id"]
                    if dep_id in by_id and dep_id not in seen_selected:
                        seen_selected.add(dep_id)
                        selected.append(by_id[dep_id])

        lines = [
            "The user selected the following skills via Skill Manager. Before answering, read each listed SKILL.md and follow its instructions strictly:"
        ]
        for sk in selected:
            safe_name = _sanitize_skill_name(str(sk["name"]), str(sk["dir_name"]))
            lines.append(f"- `{safe_name}` ({sk['group']}): `{sk['skill_md_path']}`")

        return {
            "skills": [
                {
                    "id": sk["id"],
                    "name": sk["name"],
                    "dir_name": sk["dir_name"],
                    "skill_md_path": sk["skill_md_path"],
                }
                for sk in selected
            ],
            "context_text": "\n".join(lines),
        }
