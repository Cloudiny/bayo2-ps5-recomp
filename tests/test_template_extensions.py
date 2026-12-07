# ps5-switch-recomp-template — Unit tests for extended GUI/mods/save-safety/WSL2/UFS2 helpers.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Verify 1440p/5-pos HUD INI, dynamic UFS2 -i, FTP save/mod CRUD, GameBanana, assets, and WSL2."""

from __future__ import annotations

import json
import tarfile
import zipfile
from pathlib import Path

import pytest

from builder import DATA_SLUG, PROJECT_ROOT, ffpkg, ftp_deploy, gamebanana, wsl_backend, wsl_supervisor
from scripts import gen_ps5_ini, prepare_private_wsl_image


class _FakeModFtp:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = {"/", "/data", "/mnt", "/mnt/ext1", "/mnt/ext0", "/mnt/usb0"}
        self.deleted: list[str] = []
        self.removed_dirs: list[str] = []

    def connect(self, host: str, port: int, timeout: float | None = None) -> None:
        pass

    def login(self, user: str = "", passwd: str = "") -> None:
        pass

    def set_pasv(self, val: bool) -> None:
        pass

    def quit(self) -> None:
        pass

    def close(self) -> None:
        pass

    def mkd(self, d: str) -> str:
        self.dirs.add(d)
        return d

    def cwd(self, d: str) -> None:
        if d not in self.dirs:
            raise ftp_deploy.ftplib.error_perm(f"550 Missing: {d}")

    def sendcmd(self, cmd: str) -> str:
        return "200 OK"

    def storbinary(self, cmd: str, fp: object, blocksize: int = 8192) -> None:
        remote = cmd[5:]
        self.files[remote] = fp.read()  # type: ignore[attr-defined]

    def mlsd(self, directory: str):  # type: ignore[no-untyped-def]
        prefix = directory.rstrip("/") + "/"
        seen: dict[str, str] = {}
        for fpath in self.files:
            if fpath.startswith(prefix):
                rel = fpath[len(prefix) :]
                head = rel.split("/", 1)[0]
                seen[head] = "dir" if "/" in rel else "file"
        for dpath in self.dirs:
            if dpath.startswith(prefix):
                rel = dpath[len(prefix) :]
                head = rel.split("/", 1)[0]
                if head:
                    seen[head] = "dir"
        return [(name, {"type": kind}) for name, kind in sorted(seen.items())]

    def retrlines(self, cmd: str, callback) -> None:  # type: ignore[no-untyped-def]
        directory = cmd.split(None, 1)[1]
        for name, facts in self.mlsd(directory):
            prefix = "d" if facts["type"] == "dir" else "-"
            callback(f"{prefix}rwxr-xr-x 1 user group 123 Jan 01 00:00 {name}")

    def delete(self, path: str) -> None:
        self.files.pop(path, None)
        self.deleted.append(path)

    def rmd(self, path: str) -> None:
        self.dirs.discard(path)
        self.removed_dirs.append(path)


def test_ffpkg_compute_dynamic_bpi_clamped_range(tmp_path: Path) -> None:
    small_stage = tmp_path / "small"
    small_stage.mkdir()
    (small_stage / "tiny.bin").write_bytes(b"x" * 128)
    bpi_small = ffpkg.compute_dynamic_bpi(small_stage)
    assert bpi_small == 4096

    huge_bpi = ffpkg.compute_dynamic_bpi(20 * 1024**3, 100)
    assert huge_bpi == 262144

    mid_bpi = ffpkg.compute_dynamic_bpi(8 * 1024**3, 50_000)
    assert 4096 <= mid_bpi <= 262144


def test_ftp_save_protection_across_all_drives_and_user_paths() -> None:
    for root in ftp_deploy.SUPPORTED_STORAGE_ROOTS:
        _, data_root = ftp_deploy.storage_paths(root)
        for rel in (
            "saves",
            "saves/slot0.bin",
            "user/save0.bin",
            "user/SaveData/slot1",
            "users.txt",
            "user/users.txt",
        ):
            target = f"{data_root}/{rel}"
            assert ftp_deploy.is_protected_save_path(target), f"Expected protected: {target}"
            with pytest.raises(ftp_deploy.ProtectedSavePathError):
                ftp_deploy._assert_writable_remote(target)

        mod_target = f"{data_root}/mods/my_mod/romfs/a.bin"
        assert ftp_deploy.is_protected_save_path(mod_target) is False
        assert ftp_deploy._assert_writable_remote(mod_target) == mod_target


def test_ftp_mod_crud_and_traversal_rejection(tmp_path: Path) -> None:
    mod_dir = tmp_path / "clean_mod"
    (mod_dir / "romfs" / "ui").mkdir(parents=True)
    (mod_dir / "romfs" / "ui" / "icon.bin").write_bytes(b"MODDATA")

    fake_ftp = _FakeModFtp()
    uploaded = ftp_deploy.upload_mod_folder(
        "127.0.0.1",
        mod_dir,
        mod_name="clean_mod",
        storage_root="/mnt/ext1",
        ftp_factory=lambda: fake_ftp,
    )
    expected_remote = f"/mnt/ext1/{DATA_SLUG}/mods/clean_mod/romfs/ui/icon.bin"
    assert expected_remote in uploaded
    assert fake_ftp.files[expected_remote] == b"MODDATA"

    listed = ftp_deploy.list_remote_mods("127.0.0.1", storage_root="/mnt/ext1", ftp_factory=lambda: fake_ftp)
    assert [m["name"] for m in listed] == ["clean_mod"]

    removed = ftp_deploy.delete_remote_mod("127.0.0.1", "clean_mod", storage_root="/mnt/ext1", ftp_factory=lambda: fake_ftp)
    assert removed >= 1
    assert expected_remote not in fake_ftp.files

    for bad in ("../escape", "sub/dir", ".", "..", ""):
        with pytest.raises(ValueError):
            ftp_deploy.delete_remote_mod("127.0.0.1", bad, storage_root="/data", ftp_factory=lambda: fake_ftp)


def test_gamebanana_validation_blocks_exefs_dll_reshade_zipslip_and_stages_romfs(tmp_path: Path) -> None:
    # 1. Valid RomFS mod wrapped in a single folder -> staged cleanly to <slug>/romfs/
    unpacked = tmp_path / "mod_pkg"
    (unpacked / "Wrapper" / "romfs" / "stage").mkdir(parents=True)
    (unpacked / "Wrapper" / "romfs" / "stage" / "patch.bin").write_bytes(b"OK")
    staged = gamebanana.stage_unpacked_mod_tree(unpacked, tmp_path / "mods_out", mod_name="HD Pack")
    assert (staged / "romfs" / "stage" / "patch.bin").read_bytes() == b"OK"

    # 2. ExeFS, DLL, and ReShade rejection
    for bad_rel in ("exefs/main", "subsdk0", "dxgi.dll", "ReShade.ini"):
        bad_dir = tmp_path / f"bad_{bad_rel.replace('/', '_')}"
        target = bad_dir / bad_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"BAD")
        with pytest.raises(gamebanana.IncompatibleModError):
            gamebanana.stage_unpacked_mod_tree(bad_dir, tmp_path / "mods_out", mod_name="bad_mod")

    # 3. Zip Slip traversal rejection
    bad_zip = tmp_path / "slip.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../../outside.txt", "pwned")
    with pytest.raises(gamebanana.IncompatibleModError, match="Zip Slip"):
        gamebanana._safe_extract_zip(bad_zip, tmp_path / "unzipped")


def test_gen_ps5_ini_fps_hud_positions(tmp_path: Path) -> None:
    caps = json.loads((PROJECT_ROOT / "docs" / "ps5_vk_caps.json").read_text(encoding="utf-8"))
    ini_tr = gen_ps5_ini.generate_ps5_ini(caps=caps, fps_hud=True, fps_hud_pos="top_right")
    assert "fps_hud = 1" in ini_tr
    assert "fps_hud_pos = top_right" in ini_tr

    ini_off = gen_ps5_ini.generate_ps5_ini(caps=caps, fps_hud=False, fps_hud_pos="off")
    assert "fps_hud = 0" in ini_off
    assert "fps_hud_pos = off" in ini_off

    with pytest.raises(ValueError, match="fps-hud-pos"):
        gen_ps5_ini.generate_ps5_ini(caps=caps, fps_hud_pos="center_middle")


def test_wsl_backend_supervisor_and_docker_tar_stripping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. resolve_rootfs_paths checks project/ then project/wsl/
    p1 = tmp_path / "proj1"
    p1.mkdir()
    (p1 / "wsl-rootfs.tar").write_bytes(b"tar")
    (p1 / "wsl-rootfs.tar.sha256").write_text("0" * 64 + "\n", encoding="ascii")
    img1, chk1 = wsl_backend.resolve_rootfs_paths(p1)
    assert img1 == p1 / "wsl-rootfs.tar" and chk1 == p1 / "wsl-rootfs.tar.sha256"

    p2 = tmp_path / "proj2"
    (p2 / "wsl").mkdir(parents=True)
    (p2 / "wsl" / "wsl-rootfs.tar").write_bytes(b"tar")
    (p2 / "wsl" / "wsl-rootfs.tar.sha256").write_text("0" * 64 + "\n", encoding="ascii")
    img2, chk2 = wsl_backend.resolve_rootfs_paths(p2)
    assert img2 == p2 / "wsl" / "wsl-rootfs.tar" and chk2 == p2 / "wsl" / "wsl-rootfs.tar.sha256"

    # 2. Foreign UNC distro path rejection
    wsl_backend.validate_host_path(f"\\\\wsl$\\{wsl_backend.DISTRO}\\tmp\\ok")
    for foreign in (r"\\wsl$\Ubuntu\home\user", r"\\wsl.localhost\Arch\root"):
        with pytest.raises(ValueError, match="foreign WSL distribution"):
            wsl_backend.validate_host_path(foreign)

    # 3. Dynamic action propagation in wsl_supervisor.supervise
    with pytest.raises(ValueError, match="Unsupported supervised action"):
        wsl_supervisor.supervise({}, tmp_path / "cancel", action="invalid")

    captured: list[list[str]] = []

    class _FakeProc:
        pid = 999999

        def __init__(self) -> None:
            import io

            self.stdin = io.BytesIO()

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def _fake_popen(cmd, **_kwargs):  # type: ignore[no-untyped-def]
        captured.append(list(cmd))
        return _FakeProc()

    title = tmp_path / "out" / wsl_supervisor.TITLE_ID
    title.mkdir(parents=True)
    cancel_file = tmp_path / "cancel"
    monkeypatch.setattr(wsl_supervisor.subprocess, "Popen", _fake_popen)
    rc = wsl_supervisor.supervise(
        {"title_dir": str(title)},
        cancel_file,
        convert=lambda p: Path(p),
        action="ffpkg",
    )
    assert rc == 0
    assert captured and captured[0][-2:] == ["builder.wsl_entry", "ffpkg"]

    # 4. Docker tar stripper removes ./.dockerenv and ./etc/hosts cleanly
    raw_tar = tmp_path / "raw.tar"
    clean_tar = tmp_path / "clean.tar"
    with tarfile.open(raw_tar, "w") as tf:
        for member_name, payload in (
            ("./.dockerenv", b""),
            (".dockerenv", b""),
            ("./etc/hosts", b"127.0.0.1 localhost\n"),
            ("./etc/resolv.conf", b"nameserver 1.1.1.1\n"),
            ("./etc/hostname", b"container\n"),
            ("./usr/bin/hello.txt", b"hello\n"),
        ):
            p = tmp_path / member_name.replace("/", "_").lstrip(".")
            p.write_bytes(payload)
            tf.add(p, arcname=member_name)

    prepare_private_wsl_image._strip_docker_export(raw_tar, clean_tar)
    with tarfile.open(clean_tar, "r") as tf:
        kept = {m.name for m in tf.getmembers()}
    assert kept == {"usr/bin/hello.txt"}


def test_template_builder_assets_exist_and_valid_png() -> None:
    assets_dir = PROJECT_ROOT / "builder" / "assets"
    for name in ("builder-icon.png", "check.png", "chevron.png"):
        path = assets_dir / name
        assert path.is_file(), f"Missing template PNG asset: {path}"
        raw = path.read_bytes()
        assert raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) > 64


def test_gamebanana_subfeed_search_views_and_gui_structure(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "_aRecords": [
            {
                "_idRow": 777001,
                "_sName": "Sample RomFS Overhaul",
                "_aSubmitter": {"_sName": "ModAuthor"},
                "_aCategory": {"_sName": "Overhauls"},
                "_nDownloadCount": 0,
                "_nViewCount": 4321,
                "_nLikeCount": 55,
                "_sProfileUrl": "https://gamebanana.com/mods/777001",
                "_aPreviewMedia": {
                    "_aImages": [
                        {"_sBaseUrl": "https://images.gamebanana.com/img/ss/mods", "_sFile220": "thumb_220.jpg"}
                    ]
                },
            }
        ]
    }
    calls: list[str] = []

    def _fake_get(url: str) -> dict[str, object]:
        calls.append(url)
        return payload

    monkeypatch.setattr(gamebanana, "_http_get_json", _fake_get)
    browse = gamebanana.fetch_mods(12345, sort="default")
    assert len(browse) == 1
    assert "Game/12345/Subfeed" in calls[0] and "_sSort=default" in calls[0]
    assert browse[0].views == 4321
    assert browse[0].category == "Overhauls"
    assert browse[0].thumb_url == "https://images.gamebanana.com/img/ss/mods/thumb_220.jpg"

    search_hits = gamebanana.fetch_mods(12345, search="Overhaul")
    assert len(search_hits) == 1
    assert "Util/Search/Results" in calls[1] and "_idGameRow=12345" in calls[1]

    gui_src = (PROJECT_ROOT / "builder" / "gui.py").read_text(encoding="utf-8")
    assert "class SidebarNavItem(QFrame):" in gui_src
    assert "class AspectThumbWidget(QWidget):" in gui_src
    assert "class ClickableModCard(QFrame):" in gui_src
    assert "self.mods_sub_stack = QStackedWidget()" in gui_src
    assert "self.cat_bar_layout = QHBoxLayout(self.cat_bar_host)" in gui_src
    assert "self.btn_mods_next = QPushButton()" in gui_src
    assert 'app.setStyle("Fusion")' in gui_src

    # Verify categories & multi-page Subfeed/Mod-Index helpers
    def _fake_paged(url: str) -> object:
        if "Mod/Categories" in url:
            return [{"_idRow": 500, "_sName": "Skins", "_nItemCount": 42}]
        if "Mod/Index" in url:
            return {
                "_aMetadata": {"_nRecordCount": 42, "_nPerpage": 30, "_bIsComplete": False},
                "_aRecords": [{"_idRow": 900 + i, "_sName": f"Mod {i}"} for i in range(30)],
            }
        if "_csvModelInclusions=Sound" in url:
            return {"_aMetadata": {"_nRecordCount": 2, "_bIsComplete": True}, "_aRecords": [{"_idRow": 80, "_sName": "Snd", "_sModelName": "Sound"}]}
        if "_nPage=1" in url:
            return {"_aMetadata": {"_nRecordCount": 44, "_bIsComplete": False}, "_aRecords": [{"_idRow": i + 1, "_sName": f"A{i}"} for i in range(15)]}
        return {"_aMetadata": {"_nRecordCount": 44, "_bIsComplete": False}, "_aRecords": [{"_idRow": i + 20, "_sName": f"B{i}"} for i in range(15)]}

    monkeypatch.setattr(gamebanana, "_http_get_json", _fake_paged)
    cats = gamebanana.fetch_categories(12345)
    assert [(c.name, c.item_count) for c in cats] == [("Skins", 42), ("Sounds", 2)]
    all_page = gamebanana.fetch_mods_page(12345, page=1, per_page=30)
    assert len(all_page.mods) == 30 and all_page.total_count == 44 and not all_page.is_complete
    cat_page = gamebanana.fetch_mods_page(12345, page=1, per_page=30, category_id=500)
    assert len(cat_page.mods) == 30 and cat_page.total_count == 42
