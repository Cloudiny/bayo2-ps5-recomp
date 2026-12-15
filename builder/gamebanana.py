# ps5-switch-recomp-template — Parameterized GameBanana API v11 mod browser & RomFS stager.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Browse, preview, download, validate, and stage GameBanana RomFS mods safely."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from builder import APP_NAME, APP_TITLE, DEFAULT_PS_PROMPTS_MOD, GAMEBANANA_GAME_ID, __version__

GB_API_ROOT = "https://gamebanana.com/apiv11"
DEFAULT_GAMEBANANA_GAME_ID = int(GAMEBANANA_GAME_ID or 0)
USER_AGENT = f"Mozilla/5.0 (X11; Linux x86_64) {APP_NAME}/{__version__}"

SORT_OPTIONS: tuple[str, ...] = (
    "default",
    "new",
    "updated",
    "most_downloaded",
    "most_liked",
)
_SORT_ALIASES: dict[str, str] = {
    "default": "default",
    "new": "new",
    "updated": "updated",
    "most_downloaded": "default",
    "most_liked": "default",
    "generic_mostdownloaded": "default",
    "generic_mostliked": "default",
    "generic_newest": "new",
    "generic_latestupdated": "updated",
}
_INDEX_SORT_MAP: dict[str, str] = {
    "default": "Generic_Newest",
    "new": "Generic_Newest",
    "generic_newest": "Generic_Newest",
    "updated": "Generic_LatestUpdated",
    "generic_latestupdated": "Generic_LatestUpdated",
    "most_downloaded": "Generic_MostDownloaded",
    "generic_mostdownloaded": "Generic_MostDownloaded",
    "most_liked": "Generic_MostLiked",
    "generic_mostliked": "Generic_MostLiked",
}

FORBIDDEN_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".exe",
        ".dll",
        ".asi",
        ".so",
        ".prx",
        ".pchtxt",
        ".ips",
        ".nso",
        ".nro",
        ".nsp",
        ".xci",
        ".fx",
        ".hlsl",
    }
)
FORBIDDEN_FILENAMES: frozenset[str] = frozenset(
    {
        "main",
        "main.npdm",
        "sdk",
        "rtld",
        "subsdk0",
        "subsdk1",
        "subsdk2",
        "dxgi.ini",
        "reshade.ini",
        "reshadepreset.ini",
    }
)
ROMFS_DIR_MARKERS: frozenset[str] = frozenset(
    {"romfs", "effect", "model", "sound", "movie", "font", "shader", "stage", "pack", "actor", "ui"}
)

_TAG_RE = re.compile(r"<[^>]+>")


class IncompatibleModError(ValueError):
    """Raised when a mod contains Switch ExeFS patches, Windows DLLs, ReShade, or unsafe paths."""


@dataclass
class GameBananaMod:
    mod_id: int
    name: str
    submitter: str = ""
    category: str = ""
    downloads: int = 0
    likes: int = 0
    views: int = 0
    thumb_url: str = ""
    profile_url: str = ""
    date_updated: int = 0
    model_name: str = "Mod"


@dataclass
class GameBananaCategory:
    category_id: int
    name: str
    item_count: int = 0
    model_name: str = "Mod"


@dataclass
class GameBananaPage:
    mods: list[GameBananaMod] = field(default_factory=list)
    total_count: int = 0
    page: int = 1
    per_page: int = 30
    is_complete: bool = True


@dataclass
class GameBananaFile:
    file_id: int
    filename: str
    filesize: int
    download_url: str
    description: str = ""
    md5: str = ""


@dataclass
class GameBananaModDetail:
    mod: GameBananaMod
    description_html: str = ""
    description_text: str = ""
    preview_urls: list[str] = field(default_factory=list)
    files: list[GameBananaFile] = field(default_factory=list)


def _http_get_bytes(url: str, *, timeout: float = 20.0, headers: dict[str, str] | None = None) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {url!r}")
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return resp.read()


def _http_get_json(url: str, *, timeout: float = 20.0) -> Any:
    raw = _http_get_bytes(url, timeout=timeout, headers={"Accept": "application/json"})
    return json.loads(raw.decode("utf-8", errors="replace"))


def _strip_html(raw_html: str) -> str:
    text = raw_html.replace("<br>", "\n").replace("<br/>", "\n").replace("<br />", "\n")
    text = text.replace("</p>", "\n\n").replace("</li>", "\n")
    text = _TAG_RE.sub("", text)
    return html.unescape(text).strip()


def _extract_preview_images(media_obj: Any) -> list[str]:
    if not isinstance(media_obj, dict):
        return []
    images = media_obj.get("_aImages")
    if not isinstance(images, list):
        return []
    urls: list[str] = []
    for item in images:
        if not isinstance(item, dict):
            continue
        base = str(item.get("_sBaseUrl", "")).rstrip("/")
        fname = str(item.get("_sFile", "")).lstrip("/")
        if not fname:
            fname = str(item.get("_sFile530", "") or item.get("_sFile220", "")).lstrip("/")
        if base and fname:
            urls.append(f"{base}/{fname}")
    return urls


def _extract_thumb_url(record: dict[str, Any]) -> str:
    media = record.get("_aPreviewMedia")
    if isinstance(media, dict):
        imgs = media.get("_aImages")
        if isinstance(imgs, list) and imgs:
            first = imgs[0]
            if isinstance(first, dict):
                base = str(first.get("_sBaseUrl", "")).rstrip("/")
                fname = (
                    str(first.get("_sFile530", ""))
                    or str(first.get("_sFile220", ""))
                    or str(first.get("_sFile", ""))
                ).lstrip("/")
                if base and fname:
                    return f"{base}/{fname}"
    return ""


def _parse_mod_record(record: dict[str, Any]) -> GameBananaMod:
    sub = record.get("_aSubmitter")
    sub_name = str(sub.get("_sName", "")) if isinstance(sub, dict) else ""
    cat = record.get("_aRootCategory") or record.get("_aCategory")
    cat_name = str(cat.get("_sName", "")) if isinstance(cat, dict) else ""
    model_raw = str(record.get("_sModelName") or "Mod").strip()
    model_name = "Sound" if model_raw.lower() == "sound" else "Mod"
    return GameBananaMod(
        mod_id=int(record.get("_idRow", 0) or 0),
        name=str(record.get("_sName", "Untitled Mod")),
        submitter=sub_name,
        category=cat_name,
        downloads=int(record.get("_nDownloadCount", 0) or 0),
        likes=int(record.get("_nLikeCount", 0) or 0),
        views=int(record.get("_nViewCount", 0) or 0),
        thumb_url=_extract_thumb_url(record),
        profile_url=str(record.get("_sProfileUrl", "")),
        date_updated=int(record.get("_tsDateUpdated", record.get("_tsDateModified", 0)) or 0),
        model_name=model_name,
    )


def fetch_categories(game_id: int = DEFAULT_GAMEBANANA_GAME_ID) -> list[GameBananaCategory]:
    """Fetch non-empty GameBanana mod categories plus Sounds section for *game_id*."""
    gid = int(game_id or 0)
    if gid <= 0:
        raise ValueError("GameBanana Game ID is not configured for this port.")
    url = f"{GB_API_ROOT}/Mod/Categories?{urllib.parse.urlencode({'_idGameRow': str(gid), '_sSort': 'a_to_z', '_bShowEmpty': 'false'})}"
    payload = _http_get_json(url)
    cats: list[GameBananaCategory] = []
    if isinstance(payload, list):
        for item in payload:
            if not isinstance(item, dict):
                continue
            cid = int(item.get("_idRow", 0) or 0)
            name = str(item.get("_sName", "")).strip()
            count = int(item.get("_nItemCount", 0) or 0)
            if cid > 0 and name and count > 0:
                cats.append(GameBananaCategory(category_id=cid, name=name, item_count=count, model_name="Mod"))
    cats.sort(key=lambda c: (-c.item_count, c.name.lower()))

    try:
        s_url = f"{GB_API_ROOT}/Game/{gid}/Subfeed?{urllib.parse.urlencode({'_nPage': '1', '_sSort': 'default', '_csvModelInclusions': 'Sound'})}"
        s_payload = _http_get_json(s_url)
        s_meta = s_payload.get("_aMetadata") if isinstance(s_payload, dict) else None
        s_count = int(s_meta.get("_nRecordCount", 0) or 0) if isinstance(s_meta, dict) else 0
        if s_count > 0:
            cats.append(GameBananaCategory(category_id=-1, name="Sounds", item_count=s_count, model_name="Sound"))
    except Exception:
        pass
    return cats


def fetch_mods_page(
    game_id: int = DEFAULT_GAMEBANANA_GAME_ID,
    *,
    search: str = "",
    sort: str = "default",
    page: int = 1,
    per_page: int = 30,
    category_id: int = 0,
    model_name: str = "Mod",
) -> GameBananaPage:
    """Fetch a paginated catalog slice from GameBanana v11 (Subfeed, Mod/Index, or Search)."""
    gid = int(game_id or 0)
    if gid <= 0:
        raise ValueError("GameBanana Game ID is not configured for this port.")
    ui_page = max(1, int(page))
    norm_per_page = max(1, min(50, int(per_page)))
    sort_key = (sort or "").strip().lower()
    sub_sort = _SORT_ALIASES.get(sort_key, "default")
    idx_sort = _INDEX_SORT_MAP.get(sort_key, "Generic_Newest")
    clean_query = (search or "").strip()
    is_sound = str(model_name or "").strip().lower() == "sound" or int(category_id) == -1

    def _collect(records: Any, seen: set[tuple[str, int]], out: list[GameBananaMod]) -> None:
        if not isinstance(records, list):
            return
        for rec in records:
            if not isinstance(rec, dict):
                continue
            mod = _parse_mod_record(rec)
            key = (mod.model_name, mod.mod_id)
            if mod.mod_id > 0 and key not in seen:
                seen.add(key)
                out.append(mod)

    mods: list[GameBananaMod] = []
    seen: set[tuple[str, int]] = set()
    total_count = 0
    is_complete = True

    if clean_query:
        q_model = "Sound" if is_sound else "Mod"
        params = {
            "_sModelName": q_model,
            "_idGameRow": str(gid),
            "_sOrder": "best_match",
            "_nPage": str(ui_page),
            "_sSearchString": clean_query,
        }
        payload = _http_get_json(f"{GB_API_ROOT}/Util/Search/Results?{urllib.parse.urlencode(params)}")
        _collect(payload.get("_aRecords") if isinstance(payload, dict) else [], seen, mods)
        meta = payload.get("_aMetadata") if isinstance(payload, dict) else None
        if isinstance(meta, dict):
            total_count = int(meta.get("_nRecordCount", len(mods)) or len(mods))
            is_complete = bool(meta.get("_bIsComplete", True))
        else:
            total_count = len(mods)
        norm_per_page = max(len(mods), 15)
    elif int(category_id) > 0 and not is_sound:
        params = {
            "_nPerpage": str(norm_per_page),
            "_nPage": str(ui_page),
            "_aFilters[Generic_Category]": str(int(category_id)),
            "_sSort": idx_sort,
        }
        payload = _http_get_json(f"{GB_API_ROOT}/Mod/Index?{urllib.parse.urlencode(params)}")
        _collect(payload.get("_aRecords") if isinstance(payload, dict) else [], seen, mods)
        meta = payload.get("_aMetadata") if isinstance(payload, dict) else None
        if isinstance(meta, dict):
            total_count = int(meta.get("_nRecordCount", len(mods)) or len(mods))
            is_complete = bool(meta.get("_bIsComplete", True))
        else:
            total_count = len(mods)
    elif is_sound:
        params = {
            "_nPage": str(ui_page),
            "_sSort": sub_sort,
            "_csvModelInclusions": "Sound",
        }
        payload = _http_get_json(f"{GB_API_ROOT}/Game/{gid}/Subfeed?{urllib.parse.urlencode(params)}")
        _collect(payload.get("_aRecords") if isinstance(payload, dict) else [], seen, mods)
        for m in mods:
            m.model_name = "Sound"
        meta = payload.get("_aMetadata") if isinstance(payload, dict) else None
        if isinstance(meta, dict):
            total_count = int(meta.get("_nRecordCount", len(mods)) or len(mods))
            is_complete = bool(meta.get("_bIsComplete", True))
        else:
            total_count = len(mods)
        norm_per_page = 15
    else:
        sub_p1 = (ui_page - 1) * 2 + 1
        params1 = {
            "_nPage": str(sub_p1),
            "_sSort": sub_sort,
            "_csvModelInclusions": "Mod,Sound",
        }
        p1 = _http_get_json(f"{GB_API_ROOT}/Game/{gid}/Subfeed?{urllib.parse.urlencode(params1)}")
        _collect(p1.get("_aRecords") if isinstance(p1, dict) else [], seen, mods)
        meta1 = p1.get("_aMetadata") if isinstance(p1, dict) else None
        if isinstance(meta1, dict):
            total_count = int(meta1.get("_nRecordCount", len(mods)) or len(mods))
            is_complete = bool(meta1.get("_bIsComplete", True))
        else:
            total_count = len(mods)
            is_complete = True

        if not is_complete and len(mods) < norm_per_page:
            params2 = {
                "_nPage": str(sub_p1 + 1),
                "_sSort": sub_sort,
                "_csvModelInclusions": "Mod,Sound",
            }
            p2 = _http_get_json(f"{GB_API_ROOT}/Game/{gid}/Subfeed?{urllib.parse.urlencode(params2)}")
            _collect(p2.get("_aRecords") if isinstance(p2, dict) else [], seen, mods)
            meta2 = p2.get("_aMetadata") if isinstance(p2, dict) else None
            if isinstance(meta2, dict):
                total_count = int(meta2.get("_nRecordCount", total_count) or total_count)
                is_complete = bool(meta2.get("_bIsComplete", True))
            else:
                is_complete = True

    return GameBananaPage(
        mods=mods,
        total_count=max(total_count, len(mods)),
        page=ui_page,
        per_page=norm_per_page,
        is_complete=is_complete,
    )


def fetch_mods(
    game_id: int = DEFAULT_GAMEBANANA_GAME_ID,
    *,
    search: str = "",
    sort: str = "default",
    page: int = 1,
    per_page: int = 30,
    category_id: int = 0,
    model_name: str = "Mod",
) -> list[GameBananaMod]:
    """Query GameBanana API v11 Subfeed, Category Index, or Search for *game_id* mods."""
    return fetch_mods_page(
        game_id,
        search=search,
        sort=sort,
        page=page,
        per_page=per_page,
        category_id=category_id,
        model_name=model_name,
    ).mods


def fetch_mod_detail(mod_id: int, *, model_name: str = "Mod") -> GameBananaModDetail:
    """Fetch full description, screenshot gallery URLs, and files for *mod_id*."""
    model = "Sound" if str(model_name or "").strip().lower() == "sound" else "Mod"
    url = f"{GB_API_ROOT}/{model}/{int(mod_id)}/ProfilePage"
    data = _http_get_json(url)
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected GameBanana response for {model} {mod_id}")

    mod = _parse_mod_record(data)
    if mod.mod_id <= 0:
        mod.mod_id = int(mod_id)
    mod.model_name = model

    desc_html = str(data.get("_sText", "") or data.get("_sDescription", ""))
    previews = _extract_preview_images(data.get("_aPreviewMedia"))
    if not previews and mod.thumb_url:
        previews = [mod.thumb_url]

    files: list[GameBananaFile] = []
    raw_files = data.get("_aFiles")
    if isinstance(raw_files, list):
        for item in raw_files:
            if not isinstance(item, dict):
                continue
            dl_url = str(item.get("_sDownloadUrl", "")).strip()
            if not dl_url:
                continue
            files.append(
                GameBananaFile(
                    file_id=int(item.get("_idRow", 0) or 0),
                    filename=str(item.get("_sFile", "mod.zip")),
                    filesize=int(item.get("_nFilesize", 0) or 0),
                    download_url=dl_url,
                    description=str(item.get("_sDescription", "")),
                    md5=str(item.get("_sMd5Checksum", "")),
                )
            )

    return GameBananaModDetail(
        mod=mod,
        description_html=desc_html,
        description_text=_strip_html(desc_html),
        preview_urls=previews,
        files=files,
    )


def fetch_image_bytes(url: str) -> bytes:
    """Download preview/thumbnail image bytes cleanly over HTTP(S)."""
    return _http_get_bytes(url, timeout=15.0)


def _sanitize_mod_slug(name: str) -> str:
    slug = "".join(ch if (ch.isalnum() or ch in "-_ ") else "_" for ch in (name or "").strip())
    slug = "_".join(slug.split()).strip("_.")
    return (slug[:64] or "gb_mod")


def _safe_extract_zip(archive: Path, dest: Path) -> None:
    dest_resolved = dest.resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "r") as zf:
        for info in zf.infolist():
            member_name = info.filename.replace("\\", "/")
            if member_name.startswith("/") or "\x00" in member_name:
                raise IncompatibleModError(f"Unsafe archive entry path: {info.filename!r}")
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise IncompatibleModError(f"Symlink entries are not permitted in mods: {info.filename!r}")
            target = (dest_resolved / member_name).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise IncompatibleModError(f"Zip Slip traversal blocked: {info.filename!r}")
        zf.extractall(dest_resolved)


def _extract_archive(archive: Path, dest: Path) -> None:
    low = archive.name.lower()
    if low.endswith(".zip"):
        _safe_extract_zip(archive, dest)
        return

    tool = (
        shutil.which("7z")
        or shutil.which("7za")
        or shutil.which("bsdtar")
        or (shutil.which("tar") if os.name == "nt" else None)
    )
    if not tool:
        raise IncompatibleModError(
            f"Archive {archive.name!r} requires 7z or bsdtar on PATH to unpack."
        )
    dest.mkdir(parents=True, exist_ok=True)
    if Path(tool).name.startswith("7z"):
        proc = subprocess.run(
            [tool, "x", "-y", "-snld", f"-o{dest}", str(archive)],
            capture_output=True,
            text=True,
        )
    else:
        proc = subprocess.run(
            [tool, "-xf", str(archive), "-C", str(dest)],
            capture_output=True,
            text=True,
        )
    if proc.returncode != 0:
        raise IncompatibleModError(
            f"Failed unpacking {archive.name}: {(proc.stderr or proc.stdout).strip()}"
        )


def _strip_single_wrappers(root: Path) -> Path:
    cur = root
    for _ in range(4):
        if not cur.is_dir():
            break
        entries = [p for p in cur.iterdir() if p.name not in ("__MACOSX", ".DS_Store")]
        if len(entries) == 1 and entries[0].is_dir():
            name_low = entries[0].name.lower()
            if name_low in ("romfs", "extract"):
                break
            cur = entries[0]
            continue
        break
    return cur


def _validate_extracted_mod_tree(root: Path) -> None:
    root_resolved = root.resolve()
    has_files = False
    for path in root.rglob("*"):
        if path.is_symlink():
            raise IncompatibleModError(f"Symbolic links are not allowed in PS5 mods: {path.name}")
        if path.is_dir():
            if path.name.lower() == "exefs":
                raise IncompatibleModError(
                    "ExeFS code mods cannot run on PS5 static recompilation; only RomFS mods are supported."
                )
            continue
        if not path.is_file():
            continue
        real_p = path.resolve()
        if root_resolved not in real_p.parents:
            raise IncompatibleModError(f"Path escapes extraction sandbox: {path.name}")

        rel_low = path.relative_to(root).as_posix().lower()
        if rel_low.startswith("exefs/") or "/exefs/" in rel_low:
            raise IncompatibleModError(
                "ExeFS code mods cannot run on PS5 static recompilation; only RomFS mods are supported."
            )
        fname_low = path.name.lower()
        if fname_low in FORBIDDEN_FILENAMES or path.suffix.lower() in FORBIDDEN_EXTENSIONS:
            raise IncompatibleModError(
                f"Incompatible binary/code/ReShade file detected ({path.name}). Only RomFS asset mods are supported."
            )
        if fname_low in (".ds_store", "thumbs.db"):
            continue
        has_files = True

    if not has_files:
        raise IncompatibleModError("Archive contains no installable RomFS files.")


def _find_romfs_roots(root: Path) -> list[Path]:
    """Locate explicit ``extract/romfs`` or ``romfs`` directories inside an unpacked mod tree."""
    found: list[Path] = []
    for p in sorted(root.rglob("*")):
        if not p.is_dir():
            continue
        if p.name.lower() == "romfs":
            if not any(parent in found for parent in p.parents):
                found.append(p)
    return found


def stage_unpacked_mod_tree(
    unpacked_root: Path,
    dest_mods_dir: Path,
    *,
    mod_name: str,
    meta: dict[str, Any] | None = None,
) -> Path:
    """Validate and stage an already-extracted mod folder into ``<dest_mods_dir>/<slug>/romfs/...``."""
    _validate_extracted_mod_tree(unpacked_root)
    payload_root = _strip_single_wrappers(unpacked_root)

    non_doc = [
        p
        for p in payload_root.rglob("*")
        if p.is_file() and p.suffix.lower() not in (".txt", ".md", ".url", ".html")
    ]
    if not non_doc and not any(
        p.is_dir() and p.name.lower() in ROMFS_DIR_MARKERS for p in payload_root.rglob("*")
    ):
        raise IncompatibleModError(
            f"No {APP_TITLE} RomFS mod payload files found in archive."
        )

    slug = _sanitize_mod_slug(mod_name)
    dest_mods_dir = Path(dest_mods_dir)
    dest_mods_dir.mkdir(parents=True, exist_ok=True)
    mod_out = dest_mods_dir / slug
    tmp_out = dest_mods_dir / f".{slug}.staging.{os.getpid()}"
    if tmp_out.exists():
        shutil.rmtree(tmp_out)
    romfs_out = tmp_out / "romfs"
    romfs_out.mkdir(parents=True, exist_ok=True)

    romfs_roots = _find_romfs_roots(payload_root)
    copied = 0
    if romfs_roots:
        for rr in romfs_roots:
            for item in sorted(rr.rglob("*")):
                if not item.is_file():
                    continue
                rel = item.relative_to(rr)
                dst = romfs_out / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, dst)
                copied += 1
    else:
        for item in sorted(payload_root.rglob("*")):
            if not item.is_file():
                continue
            if item.name.lower() in (".ds_store", "thumbs.db"):
                continue
            if "__MACOSX" in item.parts:
                continue
            rel = item.relative_to(payload_root)
            dst = romfs_out / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, dst)
            copied += 1

    if copied == 0:
        shutil.rmtree(tmp_out, ignore_errors=True)
        raise IncompatibleModError("Archive produced zero installable mod files.")

    if meta:
        (tmp_out / ".gb_meta.json").write_text(
            json.dumps(meta, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    if mod_out.exists():
        shutil.rmtree(mod_out)
    os.replace(tmp_out, mod_out)
    return mod_out


def download_and_stage_mod(
    mod_file: GameBananaFile,
    dest_mods_dir: Path,
    *,
    mod_name: str,
    mod_id: int = 0,
    progress_cb: Callable[[int, str], None] | None = None,
) -> Path:
    """Download *mod_file*, validate against ExeFS/ReShade/Zip Slip, and stage into `<slug>/romfs/`."""
    emit = progress_cb or (lambda _p, _m: None)
    parsed = urllib.parse.urlparse(mod_file.download_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported download URL: {mod_file.download_url!r}")

    with tempfile.TemporaryDirectory(prefix="gb_mod_") as td:
        td_path = Path(td)
        safe_fname = Path(mod_file.filename or "mod.zip").name
        archive_path = td_path / safe_fname
        emit(15, f"[mods] Downloading {safe_fname} ...")

        req = urllib.request.Request(
            mod_file.download_url, headers={"User-Agent": USER_AGENT}
        )
        with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310
            total = int(resp.headers.get("Content-Length", "0") or mod_file.filesize or 0)
            downloaded = 0
            with archive_path.open("wb") as fp:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    fp.write(chunk)
                    downloaded += len(chunk)
                    if total > 0:
                        pct = 15 + min(50, int(downloaded * 50 / total))
                        emit(pct, f"[mods] Downloading {safe_fname} ({downloaded / (1024**2):.1f} MiB)...")

        if mod_file.md5:
            h = hashlib.md5()
            with archive_path.open("rb") as fp:
                for blk in iter(lambda: fp.read(256 * 1024), b""):
                    h.update(blk)
            got_md5 = h.hexdigest().lower()
            if got_md5 != mod_file.md5.strip().lower():
                raise ValueError(
                    f"MD5 mismatch for {safe_fname}: expected {mod_file.md5.strip().lower()}, got {got_md5}"
                )

        emit(70, f"[mods] Validating and unpacking {safe_fname} ...")
        unpack_dir = td_path / "unpacked"
        _extract_archive(archive_path, unpack_dir)

        emit(85, f"[mods] Staging RomFS overlay -> {mod_name} ...")
        return stage_unpacked_mod_tree(
            unpack_dir,
            dest_mods_dir,
            mod_name=mod_name,
            meta={
                "mod_id": mod_id,
                "name": mod_name,
                "filename": safe_fname,
                "game_id": DEFAULT_GAMEBANANA_GAME_ID,
            },
        )


def ensure_default_ps_prompts_mod(
    dest_mods_dir: Path,
    *,
    spec: dict[str, Any] | None = DEFAULT_PS_PROMPTS_MOD,
    progress_cb: Callable[[int, str], None] | None = None,
) -> Path | None:
    """Best-effort download & stage of the configured GameBanana PlayStation prompts mod."""
    if not isinstance(spec, dict):
        return None
    download_url = str(spec.get("download_url") or "").strip()
    mod_name = str(spec.get("mod_name") or "").strip()
    if not download_url or not mod_name:
        return None

    emit = progress_cb or (lambda _p, _m: None)
    dest_mods_dir = Path(dest_mods_dir)
    slug = _sanitize_mod_slug(mod_name)
    cached_dir = dest_mods_dir / slug
    cached_romfs = cached_dir / "romfs"
    if cached_romfs.is_dir() and any(cached_romfs.rglob("*")):
        emit(90, f"[mods] PlayStation button prompts already staged -> {cached_dir}")
        return cached_dir

    gf = GameBananaFile(
        file_id=int(spec.get("file_id") or 0),
        filename=str(spec.get("filename") or f"{slug}.zip"),
        filesize=int(spec.get("filesize") or 0),
        download_url=download_url,
        description=f"PlayStation button prompts ({spec.get('author') or 'GameBanana'})",
        md5=str(spec.get("md5") or ""),
    )
    mod_id = int(spec.get("mod_id") or 0)
    author = str(spec.get("author") or "GameBanana")
    emit(80, f"[mods] Fetching optional PlayStation button prompts (GameBanana #{mod_id} by {author})...")
    try:
        staged = download_and_stage_mod(
            gf,
            dest_mods_dir,
            mod_name=mod_name,
            mod_id=mod_id,
            progress_cb=emit,
        )
        emit(92, f"[mods] PlayStation button prompts ready -> {staged}")
        return staged
    except Exception as exc:  # noqa: BLE001
        emit(92, f"[warn] Optional PlayStation button prompts skipped (build unaffected): {exc}")
        return None
