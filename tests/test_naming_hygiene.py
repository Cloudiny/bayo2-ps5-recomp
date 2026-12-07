# ps5-switch-recomp-template — Repository hygiene and template purity checks.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Ensure zero game dumps, keys, secrets, backup files, or leaked title tokens in code."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

LEGACY_TOKENS: tuple[str, ...] = (
    "o" "ot",
    "l" "ongshot",
    "t" "otk",
    "hy" "rule",
    "dk" "b",
    "ban" "anza",
    "orbi" "tals",
    "ba" "yo3",
    "bayo" "netta",
    "umb" "ran",
    "PPSA" "99198",
    "PPSA" "99199",
    "PPSA" "99200",
    "PPSA" "99201",
    "PPSA" "99204",
)

LEGACY_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(tok) for tok in LEGACY_TOKENS) + r")\b",
    re.IGNORECASE,
)

CODE_ROOTS = ("ps5", "builder", "scripts", "smoke")
ALLOWED_GUARD_FILES = {"scripts/make_appimage.py"}
FORBIDDEN_EXTENSIONS = (".xci", ".nsp", ".nup", ".keys")
FORBIDDEN_DIRS = ("romfs", "exefs")
FORBIDDEN_KEY_FILENAMES = ("prod.keys", "title.keys")
EXCLUDED_FILENAMES = ("eboot.bin",)
SKIP_DIR_PARTS = frozenset(
    {
        ".git",
        "third_party",
        "build",
        "out",
        "dist",
        "AppDir",
        ".local",
        ".superpowers",
        ".pytest_cache",
        "__pycache__",
        ".venv",
    }
)


def _iter_working_tree_files(root: Path) -> tuple[list[Path], list[Path]]:
    files: list[Path] = []
    empty_dirs: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIR_PARTS)
        current = Path(dirpath)
        if not dirnames and not filenames and current != root:
            empty_dirs.append(current)
        for filename in sorted(filenames):
            files.append(current / filename)
    return files, empty_dirs


def _iter_repo_files(root: Path) -> list[Path]:
    if (root / ".git").exists():
        res = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-co", "--exclude-standard"],
            check=True,
            capture_output=True,
            text=True,
        )
        candidates = [root / line for line in res.stdout.splitlines() if line]
    else:
        candidates, _ = _iter_working_tree_files(root)

    files: list[Path] = []
    for path in candidates:
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in SKIP_DIR_PARTS for part in rel.parts):
            continue
        files.append(path)
    return sorted(files)


def scan_repo_hygiene(root: Path) -> list[str]:
    violations: list[str] = []

    disk_files, empty_dirs = _iter_working_tree_files(root)
    for dpath in empty_dirs:
        rel_dir = dpath.relative_to(root)
        bad_dirs = [d for d in FORBIDDEN_DIRS if d in [p.lower() for p in rel_dir.parts]]
        if bad_dirs:
            violations.append(f"forbidden directory {bad_dirs[0]}: {rel_dir.as_posix()}/")

    for path in disk_files:
        rel = path.relative_to(root)
        rel_str = rel.as_posix()
        if rel.name.endswith("~"):
            violations.append(f"stale backup file: {rel_str}")

        dir_parts = [part.lower() for part in rel.parts[:-1]]
        bad_dirs = [d for d in FORBIDDEN_DIRS if d in dir_parts]
        if bad_dirs:
            violations.append(f"forbidden directory {bad_dirs[0]}: {rel_str}")

        name_lower = rel.name.lower()
        if name_lower in EXCLUDED_FILENAMES:
            continue

        if path.suffix.lower() in FORBIDDEN_EXTENSIONS or name_lower in FORBIDDEN_KEY_FILENAMES:
            violations.append(f"forbidden file/extension: {rel_str}")

    for path in _iter_repo_files(root):
        rel = path.relative_to(root)
        rel_str = rel.as_posix()
        if not rel.parts or rel.parts[0] not in CODE_ROOTS or rel_str in ALLOWED_GUARD_FILES:
            continue

        try:
            content = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue

        for lineno, line in enumerate(content.splitlines(), start=1):
            for match in LEGACY_PATTERN.finditer(line):
                violations.append(f"legacy token '{match.group(0)}' at {rel_str}:{lineno}")

    return list(dict.fromkeys(violations))


def test_detector_catches_forbidden_tokens_and_dumps(tmp_path: Path) -> None:
    (tmp_path / "ps5").mkdir()
    (tmp_path / "ps5" / "main.c").write_text(
        "// ps5-switch-recomp-template\nint main(void) { return 0; }\n",
        encoding="utf-8",
    )
    assert scan_repo_hygiene(tmp_path) == []

    (tmp_path / "ps5" / "bad.c").write_text(
        f"// line 1 clean\n// invalid ref: {LEGACY_TOKENS[0]}\n",
        encoding="utf-8",
    )
    (tmp_path / "romfs").mkdir()
    (tmp_path / "romfs" / "test.nsp").write_bytes(b"NSP")
    (tmp_path / "prod.keys").write_text("key = 00\n", encoding="utf-8")

    violations = scan_repo_hygiene(tmp_path)
    joined = "\n".join(violations)
    assert "ps5/bad.c:2" in joined
    assert "romfs/test.nsp" in joined
    assert "prod.keys" in joined


def test_repo_has_zero_hygiene_violations() -> None:
    violations = scan_repo_hygiene(PROJECT_ROOT)
    assert violations == [], f"Hygiene violations found: {violations}"


def test_bilingual_docs_and_config_exist() -> None:
    for rel in (
        "port_config.json",
        "README.md",
        "CREDITS.md",
        "docs/GOLDEN_RULE.md",
        "docs/GOLDEN_RULE.es.md",
        "docs/ps5_vk_caps.json",
    ):
        assert (PROJECT_ROOT / rel).is_file(), f"Missing required template file: {rel}"

    es_doc = (PROJECT_ROOT / "docs" / "GOLDEN_RULE.es.md").read_text(encoding="utf-8")
    assert "Regla de Oro" in es_doc
    assert "Almacenamiento" in es_doc
    assert "[English](GOLDEN_RULE.md)" in es_doc
    en_doc = (PROJECT_ROOT / "docs" / "GOLDEN_RULE.md").read_text(encoding="utf-8")
    assert "[Español](GOLDEN_RULE.es.md)" in en_doc
