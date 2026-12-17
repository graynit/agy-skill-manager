"""Build a clean, cross-platform release zip archive for agy-skill-manager."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ARCHIVE_ROOT = "agy-skill-manager"

FIXED_FILES = (
    "plugin.json",
    "mcp_config.json",
    "README.md",
)

DIR_GLOBS = (
    ("assets", "*"),
    ("docs", "*"),
    ("ui", "*"),
    ("server", "*.py"),
    ("scripts", "*.ps1"),
    ("scripts", "*.sh"),
    ("scripts", "package.py"),
)


def collect_release_files(project_root: Path) -> list[tuple[Path, str]]:
    """Return sorted (source_path, archive_relative_posix_path) pairs."""
    seen: set[str] = set()
    entries: list[tuple[Path, str]] = []

    for rel in FIXED_FILES:
        src = project_root / rel
        if not src.is_file():
            raise FileNotFoundError(f"Required release file missing: {src}")
        arc = f"{ARCHIVE_ROOT}/{rel}"
        if arc not in seen:
            seen.add(arc)
            entries.append((src, arc))

    for sub_dir, pattern in DIR_GLOBS:
        folder = project_root / sub_dir
        if not folder.is_dir():
            continue
        for src in sorted(folder.rglob(pattern), key=lambda p: p.as_posix().lower()):
            if not src.is_file():
                continue
            if src.name.endswith(".pyc") or "__pycache__" in src.parts:
                continue
            rel_sub = src.relative_to(folder).as_posix()
            arc = f"{ARCHIVE_ROOT}/{sub_dir}/{rel_sub}"
            if arc not in seen:
                seen.add(arc)
                entries.append((src, arc))

    entries.sort(key=lambda item: item[1])
    return entries


def build_package(output_dir: Path | None = None) -> Path:
    """Create dist/agy-skill-manager-v<version>.zip with POSIX permissions on .sh scripts."""
    manifest = json.loads((PROJECT_ROOT / "plugin.json").read_text(encoding="utf-8"))
    version = str(manifest.get("version", "0.0.0")).strip() or "0.0.0"

    dist_dir = output_dir or (PROJECT_ROOT / "dist")
    dist_dir.mkdir(parents=True, exist_ok=True)
    archive_path = dist_dir / f"agy-skill-manager-v{version}.zip"

    entries = collect_release_files(PROJECT_ROOT)
    tmp_archive = dist_dir / f".{archive_path.name}.{uuid.uuid4().hex}.tmp"
    try:
        with zipfile.ZipFile(tmp_archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for src, arc_name in entries:
                data = src.read_bytes()
                if src.suffix == ".sh" and b"\r" in data:
                    raise ValueError(f"Refusing to package CRLF shell script: {src}")
                info = zipfile.ZipInfo(arc_name)
                info.compress_type = zipfile.ZIP_DEFLATED
                # Preserve POSIX executable bit (0755) for shell scripts and 0644 for normal files
                mode = 0o100755 if src.suffix == ".sh" else 0o100644
                info.external_attr = mode << 16
                zf.writestr(info, data)
        os.replace(tmp_archive, archive_path)
    except Exception:
        if tmp_archive.exists():
            try:
                tmp_archive.unlink()
            except OSError:
                pass
        raise

    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    size_kb = archive_path.stat().st_size / 1024
    print(f"Packaged {len(entries)} files -> {archive_path} ({size_kb:.1f} KiB)")
    print(f"SHA-256: {digest}")
    return archive_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Package agy-skill-manager into a distributable zip archive.")
    parser.add_argument("--out-dir", dest="out_dir", default=None, help="Output directory (defaults to ./dist)")
    args = parser.parse_args()
    out_dir = Path(args.out_dir).expanduser().resolve(strict=False) if args.out_dir else None
    build_package(output_dir=out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
