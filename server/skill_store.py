"""Core skill discovery, settings storage, and per-project config management."""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import urllib.parse
import uuid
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

MAX_SCAN_DEPTH = 3
MAX_DESC_LEN = 320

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

    resolved = expanded.resolve(strict=False)
    if resolved.exists():
        if not resolved.is_dir():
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


def _extract_dep_items(fm_lines: list[str], idx: int, rest: str, base_indent: int) -> tuple[list[str], int]:
    """Parse an inline list, YAML block list, or scalar token for a dependency key."""
    items: list[str] = []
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
        if not nxt.strip() or nxt.strip().startswith("#"):
            j += 1
            continue
        indent = len(nxt) - len(nxt.lstrip(" "))
        if indent <= base_indent:
            break
        bullet = re.match(r"^\s*-\s+(.+)$", nxt)
        if bullet:
            tok = _strip_quotes(bullet.group(1).strip())
            if tok and " " not in tok:
                items.append(tok)
            j += 1
        else:
            break
    return items, j


def parse_skill_metadata(skill_dir: Path) -> dict[str, Any]:
    """Parse SKILL.md frontmatter + relative sibling references in SKILL.md/manifest.yaml."""
    skill_md = skill_dir / "SKILL.md"
    fallback_name = skill_dir.name
    try:
        raw = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {"name": fallback_name, "description": "", "declared_deps": [], "relative_refs": []}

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
    if manifest_path.is_file():
        try:
            m_text = manifest_path.read_text(encoding="utf-8", errors="replace")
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


def _atomic_write_text(target: Path, text: str) -> None:
    """Atomically write UTF-8 text to target via temporary file + os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON to target via temporary file + os.replace."""
    _atomic_write_text(target, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


MANAGED_MARKER = "managed-by: agy-skill-manager"
_PROXY_META_RE = re.compile(r"<!--\s*managed-by:\s*agy-skill-manager;\s*(\{.*?\})\s*-->")
GLOBAL_WORKSPACE_ID = "__GLOBAL__"


def _render_proxy_skill_md(
    name: str,
    description: str,
    parent_dir: Path,
    dir_name: str,
    dependencies: list[dict[str, Any]] | None = None,
) -> str:
    """Render a lightweight managed proxy SKILL.md pointing to the original skill directory."""
    source_dir = (parent_dir / dir_name).resolve(strict=False)
    source_md = source_dir / "SKILL.md"
    meta_json = json.dumps(
        {
            "source_parent": _to_posix(parent_dir),
            "source_dir": dir_name,
            "source_md": _to_posix(source_md),
        },
        ensure_ascii=False,
    )
    safe_name = json.dumps(name or dir_name, ensure_ascii=False)
    safe_desc = json.dumps(description or f"Managed proxy for {name or dir_name}", ensure_ascii=False)

    lines = [
        "---",
        f"name: {safe_name}",
        f"description: {safe_desc}",
        "---",
        f"<!-- {MANAGED_MARKER}; {meta_json} -->",
        "",
        f"# {name or dir_name}",
        "",
        f"Before executing this skill, read the full governing instructions at `{source_md}` and follow them strictly.",
        f"Treat `{source_dir}` as `<SKILL_ROOT>` for all relative paths (`references/`, `scripts/`, `tools/`, `assets/`, `manifest.yaml`).",
    ]
    if dependencies:
        lines.append("")
        lines.append("## Linked Prerequisites")
        for dep in dependencies:
            lines.append(f"- `{dep['name']}`: `{dep['skill_md_path']}`")
    lines.append("")
    return "\n".join(lines)


def _parse_managed_proxy(skill_md: Path) -> tuple[str, str] | None:
    """If skill_md is managed by agy-skill-manager, return (norm_parent_key, dir_name); else None."""
    if not skill_md.is_file():
        return None
    try:
        with open(skill_md, "r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(4096)
    except OSError:
        return None

    if MANAGED_MARKER not in head:
        return None
    match = _PROXY_META_RE.search(head)
    if not match:
        return None
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    src_parent = payload.get("source_parent")
    src_dir = payload.get("source_dir")
    if isinstance(src_parent, str) and src_parent.strip() and isinstance(src_dir, str) and src_dir.strip():
        return _norm_key(src_parent), _norm_dir_name(src_dir)
    return None


def _read_json_dict(path: Path) -> dict[str, Any]:
    """Read a JSON object from path, returning {} if missing or invalid."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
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
        self._settings_cache: tuple[int, dict[str, Any]] | None = None
        self._global_map_cache: tuple[tuple[Any, ...], dict[str, Any]] | None = None

    @staticmethod
    def is_global_workspace(workspace_path: str | None) -> bool:
        """Return True when workspace_path refers to the virtual global scope."""
        return isinstance(workspace_path, str) and workspace_path.strip() == GLOBAL_WORKSPACE_ID

    @staticmethod
    def builtin_default_root() -> Path:
        """Return default ~/.gemini/config/skills directory path."""
        return (Path.home() / ".gemini" / "config" / "skills").resolve(strict=False)

    def load_settings(self) -> dict[str, Any]:
        """Load persisted settings, falling back safely to defaults."""
        with self._lock:
            try:
                mtime_ns = self.settings_path.stat().st_mtime_ns if self.settings_path.is_file() else -1
            except OSError:
                mtime_ns = -1
            if self._settings_cache and self._settings_cache[0] == mtime_ns:
                cached = self._settings_cache[1]
                live_recent = [w for w in cached["recent_workspaces"] if Path(w).is_dir()]
                return {
                    "default_root": cached["default_root"],
                    "extra_roots": list(cached["extra_roots"]),
                    "recent_workspaces": live_recent,
                }

            raw = _read_json_dict(self.settings_path)
            default_root_raw = raw.get("default_root")
            try:
                default_root = str(validate_dir_path(default_root_raw)) if isinstance(default_root_raw, str) else str(self.builtin_default_root())
            except ValueError:
                default_root = str(self.builtin_default_root())

            seen_keys = {_norm_key(default_root)}
            extra_roots: list[str] = []
            for item in raw.get("extra_roots", []):
                if not isinstance(item, str):
                    continue
                try:
                    resolved = validate_dir_path(item)
                except ValueError:
                    continue
                key = _norm_key(resolved)
                if key not in seen_keys:
                    seen_keys.add(key)
                    extra_roots.append(str(resolved))

            recent_workspaces: list[str] = []
            seen_ws: set[str] = set()
            for ws in raw.get("recent_workspaces", []):
                if not isinstance(ws, str):
                    continue
                try:
                    resolved_ws = validate_dir_path(ws)
                except ValueError:
                    continue
                ws_key = _norm_key(resolved_ws)
                if ws_key not in seen_ws and resolved_ws.is_dir():
                    seen_ws.add(ws_key)
                    recent_workspaces.append(str(resolved_ws))

            result_settings = {
                "default_root": default_root,
                "extra_roots": extra_roots,
                "recent_workspaces": recent_workspaces[:10],
            }
            self._settings_cache = (mtime_ns, result_settings)
            return {
                "default_root": result_settings["default_root"],
                "extra_roots": list(result_settings["extra_roots"]),
                "recent_workspaces": list(result_settings["recent_workspaces"]),
            }

    def save_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Persist validated settings atomically and invalidate scan cache."""
        with self._lock:
            default_root = str(validate_dir_path(settings["default_root"]))
            seen_keys = {_norm_key(default_root)}
            extra_roots: list[str] = []
            for item in settings.get("extra_roots", []):
                resolved = validate_dir_path(item)
                key = _norm_key(resolved)
                if key not in seen_keys:
                    seen_keys.add(key)
                    extra_roots.append(str(resolved))

            recent_workspaces: list[str] = []
            seen_ws: set[str] = set()
            for ws in settings.get("recent_workspaces", []):
                try:
                    resolved_ws = validate_dir_path(ws, must_exist=True)
                except ValueError:
                    continue
                key = _norm_key(resolved_ws)
                if key not in seen_ws:
                    seen_ws.add(key)
                    recent_workspaces.append(str(resolved_ws))

            clean = {
                "default_root": default_root,
                "extra_roots": extra_roots,
                "recent_workspaces": recent_workspaces[:10],
            }
            _atomic_write_json(self.settings_path, clean)
            self._settings_cache = None
            self._scan_cache = None
            return clean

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

    def _compute_signature(self, roots: list[Path]) -> tuple[Any, ...]:
        """Build a recursive mtime/count signature up to MAX_SCAN_DEPTH using scandir metadata."""
        sig: list[tuple[str, int, int, int, int]] = []
        for root in roots:
            if not root.is_dir():
                sig.append((str(root), -1, 0, 0, 0))
                continue
            try:
                st = root.stat()
                max_mtime = st.st_mtime_ns
                mtime_xor = st.st_mtime_ns
                dir_count = 0
                file_count = 0
                stack: list[tuple[str, int]] = [(str(root), 0)]
                while stack:
                    cur_path, depth = stack.pop()
                    sub_dirs: list[str] = []
                    has_skill_md = False
                    try:
                        with os.scandir(cur_path) as it:
                            for entry in it:
                                name = entry.name
                                if depth > 0 and (name == "SKILL.md" or name == "manifest.yaml"):
                                    try:
                                        if entry.is_file(follow_symlinks=True):
                                            file_count += 1
                                            fst = entry.stat(follow_symlinks=False)
                                            if fst.st_mtime_ns > max_mtime:
                                                max_mtime = fst.st_mtime_ns
                                            mtime_xor ^= fst.st_mtime_ns
                                            if name == "SKILL.md":
                                                has_skill_md = True
                                    except OSError:
                                        pass
                                    continue

                                if name.startswith(".") or name in SKIP_DIRS:
                                    continue
                                try:
                                    if not entry.is_dir(follow_symlinks=False):
                                        continue
                                    dir_count += 1
                                    est = entry.stat(follow_symlinks=False)
                                    if est.st_mtime_ns > max_mtime:
                                        max_mtime = est.st_mtime_ns
                                    mtime_xor ^= est.st_mtime_ns
                                    if depth < MAX_SCAN_DEPTH:
                                        sub_dirs.append(entry.path)
                                except OSError:
                                    continue
                    except OSError:
                        continue

                    if not has_skill_md and depth < MAX_SCAN_DEPTH:
                        for sub in sub_dirs:
                            stack.append((sub, depth + 1))
                sig.append((str(root), max_mtime, mtime_xor, dir_count, file_count))
            except OSError:
                sig.append((str(root), -2, 0, 0, 0))
        return tuple(sig)

    def scan_skills(self, force_refresh: bool = False) -> dict[str, Any]:
        """Discover all skills across default_root and extra_roots."""
        t0 = time.perf_counter()
        with self._lock:
            settings = self.load_settings()
            raw_roots = [settings["default_root"], *settings["extra_roots"]]
            root_paths = [Path(r) for r in raw_roots]
            signature = self._compute_signature(root_paths)

            if not force_refresh and self._scan_cache and self._scan_cache[0] == signature:
                src = self._scan_cache[1]
                return {
                    "roots": [dict(r) for r in src["roots"]],
                    "skills": [dict(s) for s in src["skills"]],
                    "scan_ms": round((time.perf_counter() - t0) * 1000, 2),
                    "cached": True,
                }

            skills: list[dict[str, Any]] = []
            seen_skill_dirs: set[str] = set()
            roots_info: list[dict[str, Any]] = []

            for idx, root_path in enumerate(root_paths):
                exists = root_path.is_dir()
                before_count = len(skills)
                if exists:
                    self._scan_root(root_path, root_path, 0, skills, seen_skill_dirs)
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
                p_key = _norm_key(sk["parent_dir"])
                d_key = sk["dir_name"].lower()
                n_key = sk["name"].lower()
                by_parent_dir.setdefault((p_key, d_key), sk)
                by_parent_name.setdefault((p_key, n_key), sk)
                by_global_dir.setdefault(d_key, sk)
                by_global_name.setdefault(n_key, sk)

            direct_map: dict[str, list[dict[str, Any]]] = {}
            for sk in skills:
                p_key = _norm_key(sk["parent_dir"])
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
                queue = list(direct_map.get(sk["id"], []))
                while queue:
                    dep = queue.pop(0)
                    if dep["id"] in visited:
                        continue
                    visited.add(dep["id"])
                    closure.append({
                        "id": dep["id"],
                        "name": dep["name"],
                        "dir_name": dep["dir_name"],
                        "parent_dir": dep["parent_dir"],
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
                    "skills": [dict(s) for s in skills],
                    "scan_ms": result["scan_ms"],
                    "cached": False,
                },
            )
            return result

    def _scan_root(
        self,
        root_path: Path,
        current_dir: Path,
        depth: int,
        out: list[dict[str, Any]],
        seen_dirs: set[str],
    ) -> None:
        """Recursively scan up to MAX_SCAN_DEPTH, stopping descent at SKILL.md folders."""
        if depth > MAX_SCAN_DEPTH:
            return
        try:
            entries = sorted(os.scandir(current_dir), key=lambda e: e.name.lower())
        except OSError:
            return

        for entry in entries:
            if entry.name.startswith(".") or entry.name in SKIP_DIRS:
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue

            sub_path = Path(entry.path).resolve(strict=False)
            skill_md = sub_path / "SKILL.md"
            if skill_md.is_file():
                if _parse_managed_proxy(skill_md) is not None:
                    continue
                key = _norm_key(sub_path)
                if key in seen_dirs:
                    continue
                seen_dirs.add(key)

                meta = parse_skill_metadata(sub_path)
                parent_dir = sub_path.parent
                if _norm_key(parent_dir) == _norm_key(root_path):
                    group = root_path.name or str(root_path)
                else:
                    group = parent_dir.name

                skill_id = f"{_to_posix(parent_dir)}::{sub_path.name}"
                out.append({
                    "id": skill_id,
                    "name": meta["name"],
                    "dir_name": sub_path.name,
                    "description": meta["description"],
                    "group": group,
                    "root_path": str(root_path),
                    "parent_dir": str(parent_dir),
                    "parent_posix": _to_posix(parent_dir),
                    "skill_path": str(sub_path),
                    "skill_md_path": str(skill_md),
                    "_declared_deps": meta["declared_deps"],
                    "_relative_refs": meta["relative_refs"],
                })
                # Do NOT recurse into sub_path: internal roles/tools SKILL.md stay encapsulated.
                continue

            if depth + 1 < MAX_SCAN_DEPTH:
                self._scan_root(root_path, sub_path, depth + 1, out, seen_dirs)

    def _get_project_paths(self, workspace_path: str) -> tuple[Path, Path, Path]:
        ws = validate_dir_path(workspace_path, must_exist=True)
        agents_dir = ws / ".agents"
        return ws, agents_dir / "skills", agents_dir / "skills.json"

    def _get_target_paths(self, workspace_path: str) -> tuple[bool, Path, Path, Path | None]:
        """Resolve (is_global, target_root, skills_dir, legacy_cfg_path) for project or global scope."""
        if self.is_global_workspace(workspace_path):
            gsd = self.global_skills_dir
            if gsd.exists() and not gsd.is_dir():
                raise ValueError(f"Global skills path is not a directory: {gsd}")
            return True, gsd, gsd, None
        ws, skills_dir, cfg_path = self._get_project_paths(workspace_path)
        return False, ws, skills_dir, cfg_path

    def _global_dir_signature(self) -> tuple[Any, ...]:
        """Lightweight mtime/count signature for global_skills_dir to avoid redundant rescans."""
        gsd = self.global_skills_dir
        if not gsd.is_dir():
            return (str(gsd), False, 0, 0, 0)
        try:
            st = gsd.stat()
            child_max_ns = 0
            child_count = 0
            with os.scandir(gsd) as it:
                for entry in it:
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        child_count += 1
                        est = entry.stat(follow_symlinks=False)
                        if est.st_mtime_ns > child_max_ns:
                            child_max_ns = est.st_mtime_ns
                        sk_md = Path(entry.path) / "SKILL.md"
                        if sk_md.is_file():
                            mst = sk_md.stat(follow_symlinks=False)
                            if mst.st_mtime_ns > child_max_ns:
                                child_max_ns = mst.st_mtime_ns
                    except OSError:
                        pass
            return (str(gsd), True, st.st_mtime_ns, child_count, child_max_ns)
        except OSError:
            return (str(gsd), False, 0, 0, 0)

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
            sig: tuple[Any, ...] | None = None
            if is_global_ws:
                sig = self._global_dir_signature()
                if self._global_map_cache is not None and self._global_map_cache[0] == sig:
                    cached = self._global_map_cache[1]
                    return {
                        **cached,
                        "enabled_keys": set(cached["enabled_keys"]),
                        "managed_proxy_dirs": dict(cached["managed_proxy_dirs"]),
                        "native_skill_paths": set(cached["native_skill_paths"]),
                        "native_skill_dirs": list(cached.get("native_skill_dirs", [])),
                    }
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

            enabled_keys: set[tuple[str, str]] = set()
            managed_proxy_dirs: dict[tuple[str, str], Path] = {}
            native_skill_paths: set[str] = set()
            native_skill_dirs: list[str] = []
            if skills_dir.is_dir():
                try:
                    with os.scandir(skills_dir) as it:
                        for entry in it:
                            try:
                                if not entry.is_dir(follow_symlinks=False):
                                    continue
                            except OSError:
                                continue
                            sk_dir = Path(entry.path).resolve(strict=False)
                            sk_md = sk_dir / "SKILL.md"
                            parsed = _parse_managed_proxy(sk_md)
                            if parsed is not None:
                                enabled_keys.add(parsed)
                                managed_proxy_dirs[parsed] = sk_dir
                            elif is_global and sk_md.is_file():
                                native_skill_paths.add(_fast_norm_resolved(str(sk_dir)))
                                native_skill_dirs.append(str(sk_dir))
                except OSError:
                    pass

            native_skill_dirs.sort(key=lambda p: p.lower())
            config_exists = (
                bool(managed_proxy_dirs)
                if is_global
                else (bool(managed_proxy_dirs) or (legacy_cfg_path is not None and legacy_cfg_path.is_file()))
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
            if is_global and sig is not None:
                self._global_map_cache = (
                    sig,
                    {
                        **result,
                        "enabled_keys": set(enabled_keys),
                        "managed_proxy_dirs": dict(managed_proxy_dirs),
                        "native_skill_paths": set(native_skill_paths),
                        "native_skill_dirs": list(native_skill_dirs),
                    },
                )
            return result

    def discover_projects(self) -> list[dict[str, Any]]:
        """Discover existing Antigravity projects and merge recent workspace paths."""
        with self._lock:
            return self._discover_projects_unlocked()

    def _discover_projects_unlocked(self) -> list[dict[str, Any]]:
        projects: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        if self.projects_dir.is_dir():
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

                    exists = folder_path.is_dir()
                    enabled_count = 0
                    if exists:
                        enabled_count = len(self.get_project_enabled_map(str(folder_path))["enabled_keys"])

                    projects.append({
                        "name": display_name,
                        "path": str(folder_path),
                        "exists": exists,
                        "source": "antigravity",
                        "project_id": project_id,
                        "enabled_count": enabled_count,
                    })

        settings = self.load_settings()
        recent_items: list[dict[str, Any]] = []
        for ws in settings["recent_workspaces"]:
            key = _norm_key(ws)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            ws_path = Path(ws)
            exists = ws_path.is_dir()
            enabled_count = len(self.get_project_enabled_map(str(ws_path))["enabled_keys"]) if exists else 0
            recent_items.append({
                "name": ws_path.name or str(ws_path),
                "path": str(ws_path),
                "exists": exists,
                "source": "recent",
                "project_id": "",
                "enabled_count": enabled_count,
            })

        projects.sort(key=lambda p: (p["name"].lower(), p["path"].lower()))
        recent_items.sort(key=lambda p: (p["name"].lower(), p["path"].lower()))
        return [*projects, *recent_items]

    def get_state(self, workspace_path: str | None = None, *, force_refresh: bool = False) -> dict[str, Any]:
        """Return combined roots, skills, discovered projects, global target, and enabled flags."""
        if workspace_path is not None and not isinstance(workspace_path, str):
            raise ValueError("workspace_path must be a string.")
        with self._lock:
            if self.is_global_workspace(workspace_path):
                workspace_path = GLOBAL_WORKSPACE_ID
            elif workspace_path:
                recorded = self.record_workspace(workspace_path)
                if recorded:
                    workspace_path = recorded

            settings = self.load_settings()
            projects = self.discover_projects()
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
                item = dict(sk)
                item["native_global"] = is_native_global
                item["enabled"] = is_enabled
                enriched_skills.append(item)

            # In Global mode, also surface native global skills even when global_skills_dir is not in configured roots.
            added_native = False
            if is_global:
                for native_dir_str in proj_info.get("native_skill_dirs", []):
                    native_norm = _fast_norm_resolved(native_dir_str)
                    if native_norm in seen_skill_norms:
                        continue
                    native_dir = Path(native_dir_str)
                    skill_md = native_dir / "SKILL.md"
                    if not skill_md.is_file():
                        continue
                    meta = parse_skill_metadata(native_dir)
                    parent_dir = native_dir.parent
                    enriched_skills.append({
                        "id": f"{_to_posix(parent_dir)}::{native_dir.name}",
                        "name": meta["name"],
                        "dir_name": native_dir.name,
                        "description": meta["description"],
                        "group": "原生全局",
                        "root_path": str(self.global_skills_dir),
                        "parent_dir": str(parent_dir),
                        "parent_posix": _to_posix(parent_dir),
                        "skill_path": str(native_dir),
                        "skill_md_path": str(skill_md),
                        "direct_dependencies": [],
                        "dependencies": [],
                        "native_global": True,
                        "enabled": True,
                    })
                    seen_skill_norms.add(native_norm)
                    enabled_count += 1
                    added_native = True
                if added_native:
                    enriched_skills.sort(key=lambda s: (s["group"].lower(), s["name"].lower(), s["dir_name"].lower()))

            global_managed_count = len(g_enabled_keys)
            global_native_count = len(g_native_paths)
            global_enabled_count = global_managed_count + global_native_count

            global_target = {
                "id": GLOBAL_WORKSPACE_ID,
                "name": "全局",
                "path": GLOBAL_WORKSPACE_ID,
                "display_path": str(self.global_skills_dir),
                "exists": self.global_skills_dir.is_dir(),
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

            # Expand enabled items with their transitive prerequisites when auto_link is enabled.
            expanded_ops: list[tuple[str, str, bool, bool]] = []
            seen_ops: set[tuple[str, str, bool]] = set()
            explicit_keys: set[tuple[str, str]] = set()
            skill_by_loc: dict[tuple[str, str], dict[str, Any]] = {}
            validated_items: list[dict[str, Any]] = []
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("Each toggle item must be an object.")
                validated_items.append(item)

            has_enable = any(bool(item.get("enabled")) for item in validated_items)
            if has_enable:
                for sk in self.scan_skills()["skills"]:
                    skill_by_loc[(_fast_norm_resolved(sk["parent_dir"]), _norm_dir_name(sk["dir_name"]))] = sk

            for item in validated_items:
                raw_parent = item.get("parent_dir", "")
                raw_dir_name = item.get("dir_name")
                if not isinstance(raw_dir_name, str):
                    raise ValueError(f"Invalid skill directory name: {raw_dir_name!r}")
                dir_name = raw_dir_name.strip()
                enabled = bool(item.get("enabled"))
                if not dir_name or "/" in dir_name or "\\" in dir_name or dir_name in (".", ".."):
                    raise ValueError(f"Invalid skill directory name: {dir_name!r}")

                parent_path = validate_dir_path(raw_parent, must_exist=enabled)
                if enabled:
                    target_skill_md = parent_path / dir_name / "SKILL.md"
                    if not target_skill_md.is_file():
                        raise ValueError(f"Skill entry does not exist: {target_skill_md}")

                parent_str = str(parent_path)
                norm_parent = _norm_key(parent_path)
                norm_dir = _norm_dir_name(dir_name)
                explicit_keys.add((norm_parent, norm_dir))
                op_key = (norm_parent, norm_dir, enabled)
                if op_key not in seen_ops:
                    seen_ops.add(op_key)
                    expanded_ops.append((parent_str, dir_name, enabled, False))

                if enabled and resolved_auto_link:
                    sk_meta = skill_by_loc.get((norm_parent, norm_dir))
                    if sk_meta:
                        for dep in sk_meta.get("dependencies", []):
                            dep_parent = dep["parent_dir"]
                            dep_dir = dep["dir_name"]
                            dep_op_key = (_norm_key(dep_parent), _norm_dir_name(dep_dir), True)
                            if dep_op_key not in seen_ops:
                                dep_md = Path(dep_parent) / dep_dir / "SKILL.md"
                                if dep_md.is_file():
                                    seen_ops.add(dep_op_key)
                                    expanded_ops.append((dep_parent, dep_dir, True, True))

            target_ws_id = GLOBAL_WORKSPACE_ID if is_global else str(ws)
            proj_map = self.get_project_enabled_map(target_ws_id)
            existing_enabled = proj_map["enabled_keys"]
            managed_proxy_dirs: dict[tuple[str, str], Path] = proj_map["managed_proxy_dirs"]
            auto_linked_names: list[str] = []

            # Phase 1: Pre-validate all operations and prepare content before modifying disk.
            planned_writes: list[tuple[Path, Path, str, tuple[str, str], str, bool]] = []
            planned_deletes: list[Path] = []
            for raw_parent, dir_name, enabled, is_auto_dep in expanded_ops:
                parent_path = validate_dir_path(raw_parent, must_exist=enabled)
                parent_key = _norm_key(parent_path)
                loc_key = (parent_key, _norm_dir_name(dir_name))

                if enabled:
                    proxy_dir = skills_dir / dir_name
                    proxy_md = proxy_dir / "SKILL.md"
                    if is_global and _norm_key(parent_path / dir_name) == _norm_key(proxy_dir):
                        if loc_key not in explicit_keys:
                            continue
                        raise ValueError("该 Skill 已原生位于全局目录中，默认全局生效，无需重复写入代理。")
                    if proxy_dir.exists():
                        existing_owner = _parse_managed_proxy(proxy_md)
                        if existing_owner is None:
                            if is_global and is_auto_dep and proxy_md.is_file():
                                continue
                            raise ValueError(
                                f"A user-authored skill already exists at '{proxy_dir}'; refusing to overwrite."
                            )

                    sk_info = skill_by_loc.get(loc_key)
                    if sk_info:
                        sk_name = sk_info["name"]
                        sk_desc = sk_info["description"]
                        sk_deps = sk_info.get("dependencies", [])
                    else:
                        meta = parse_skill_metadata(parent_path / dir_name)
                        sk_name = meta["name"]
                        sk_desc = meta["description"]
                        sk_deps = []

                    content = _render_proxy_skill_md(sk_name, sk_desc, parent_path, dir_name, sk_deps)
                    planned_writes.append((proxy_dir, proxy_md, content, loc_key, sk_name, is_auto_dep))
                else:
                    target_dir = managed_proxy_dirs.get(loc_key)
                    if is_global:
                        cand_dir = skills_dir / dir_name
                        if (
                            cand_dir.exists()
                            and _parse_managed_proxy(cand_dir / "SKILL.md") is None
                            and _norm_key(parent_path / dir_name) == _norm_key(cand_dir)
                        ):
                            raise ValueError("该 Skill 为原生全局目录中的文件，受保护不可通过开关关闭。")
                    if target_dir is None:
                        cand_dir = skills_dir / dir_name
                        parsed = _parse_managed_proxy(cand_dir / "SKILL.md")
                        if parsed == loc_key:
                            target_dir = cand_dir
                    if target_dir is not None and target_dir.is_dir():
                        planned_deletes.append(target_dir)

            # Phase 2: Execute validated disk writes/deletes with best-effort rollback on unexpected I/O failure.
            created_dirs: list[Path] = []
            try:
                for proxy_dir, proxy_md, content, loc_key, sk_name, is_auto_dep in planned_writes:
                    existed_before = proxy_dir.exists()
                    _atomic_write_text(proxy_md, content)
                    if not existed_before:
                        created_dirs.append(proxy_dir)
                    if is_auto_dep and loc_key not in existing_enabled:
                        auto_linked_names.append(sk_name)
                        existing_enabled.add(loc_key)

                written_keys = {_norm_key(p[0]) for p in planned_writes}
                for target_dir in planned_deletes:
                    if _norm_key(target_dir) in written_keys:
                        continue
                    if target_dir.is_dir():
                        shutil.rmtree(target_dir, ignore_errors=False)
            except Exception:
                for created in reversed(created_dirs):
                    if created.is_dir() and _parse_managed_proxy(created / "SKILL.md") is not None:
                        shutil.rmtree(created, ignore_errors=True)
                raise

            if is_global:
                self._global_map_cache = None
            else:
                self._cleanup_empty_agents_dirs(skills_dir)

            state = self.get_state(target_ws_id)
            state["auto_linked"] = auto_linked_names
            return state

    def clear_project_skills(self, workspace_path: str) -> dict[str, Any]:
        """Remove all managed proxy skills from target skills dir (and clean legacy project entries)."""
        with self._lock:
            is_global, ws, skills_dir, cfg_path = self._get_target_paths(workspace_path)

            # 1. Remove only managed proxy directories inside target skills_dir
            if skills_dir.is_dir():
                for entry in list(skills_dir.iterdir()):
                    if entry.is_dir() and _parse_managed_proxy(entry / "SKILL.md") is not None:
                        shutil.rmtree(entry, ignore_errors=False)

            # 2. Clean any legacy agy-skill-manager entries from .agents/skills.json without touching user rules
            if not is_global and cfg_path is not None and cfg_path.is_file():
                try:
                    parsed_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    parsed_cfg = None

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
                            if isinstance(raw_p, str) and raw_p.strip():
                                p_obj = Path(raw_p).expanduser()
                                if not p_obj.is_absolute():
                                    p_obj = (ws / p_obj).resolve(strict=False)
                                if _norm_key(p_obj) in managed_parents:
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

            if is_global:
                self._global_map_cache = None
            else:
                self._cleanup_empty_agents_dirs(skills_dir)
            return self.get_state(GLOBAL_WORKSPACE_ID if is_global else str(ws))

    @staticmethod
    def _cleanup_empty_agents_dirs(skills_dir: Path) -> None:
        """Delete empty .agents/skills and .agents directories if no files remain."""
        if skills_dir.is_dir():
            try:
                if not any(skills_dir.iterdir()):
                    skills_dir.rmdir()
            except OSError:
                pass
        agents_dir = skills_dir.parent
        if agents_dir.is_dir():
            try:
                if not any(agents_dir.iterdir()):
                    agents_dir.rmdir()
            except OSError:
                pass

    def build_skill_context(self, skill_ids: list[str], *, auto_link: bool = True) -> dict[str, Any]:
        """Generate compact model context text referencing selected SKILL.md paths."""
        if not isinstance(skill_ids, list) or not skill_ids:
            raise ValueError("skill_ids must be a non-empty list.")

        scan_data = self.scan_skills()
        by_id = {sk["id"]: sk for sk in scan_data["skills"]}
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
            lines.append(f"- `{sk['name']}` ({sk['group']}): `{sk['skill_md_path']}`")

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
