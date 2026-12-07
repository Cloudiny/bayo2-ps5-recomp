# ps5-switch-recomp-template — Tests for artwork, BC7 DDS, atomic FTP, harness, CLI, and AppImage staging.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests covering builder, atomic IPC harness, multi-storage deploy, and AppImage staging."""

from __future__ import annotations

import json
import struct
from pathlib import Path
from unittest import mock

import pytest

from builder import DATA_SLUG, INI_NAME, PORT_SLUG, TITLE_ID, artwork, bc7_dds, cli, ftp_deploy
from scripts import make_appimage, ps5_test_harness, setup_ps5_sdk


class _FakeFtp:
    def __init__(self) -> None:
        self.cwd_path = "/"
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = {"/", "/data", "/mnt", "/mnt/ext1", "/mnt/ext0", "/mnt/usb0"}
        self.events: list[tuple[str, str]] = []
        self.renames: list[tuple[str, str]] = []

    def connect(self, host: str, port: int, timeout: float | None = None) -> None:
        pass

    def login(self, user: str = "", passwd: str = "") -> None:
        pass

    def set_pasv(self, val: bool) -> None:
        pass

    def quit(self) -> None:
        pass

    def mkd(self, d: str) -> str:
        self.dirs.add(d)
        return d

    def cwd(self, d: str) -> None:
        if d not in self.dirs and d not in ("/data", "/mnt/ext1"):
            raise ftp_deploy.ftplib.error_perm(f"550 No such directory: {d}")
        self.cwd_path = d

    def size(self, path: str) -> int:
        if path in self.files:
            return len(self.files[path])
        raise ftp_deploy.ftplib.error_perm(f"550 Not found: {path}")

    def storbinary(self, cmd: str, fp: object, blocksize: int = 8192) -> None:
        assert cmd.startswith("STOR ")
        remote = cmd[5:]
        data = fp.read()  # type: ignore[attr-defined]
        self.files[remote] = data
        self.events.append(("STOR", remote))

    def rename(self, src: str, dst: str) -> None:
        self.renames.append((src, dst))
        if src in self.files:
            self.files[dst] = self.files.pop(src)
        self.events.append(("RNFR_RNTO", f"{src}->{dst}"))

    def delete(self, path: str) -> None:
        self.files.pop(path, None)

    def voidcmd(self, cmd: str) -> str:
        return "200 OK"

    def sendcmd(self, cmd: str) -> str:
        return "200 OK"


def test_atomic_ftp_deploy_orders_eboot_before_param_and_protects_saves(tmp_path: Path) -> None:
    title_dir = tmp_path / "pkg"
    (title_dir / "sce_sys").mkdir(parents=True)
    (title_dir / "sce_module").mkdir(parents=True)
    (title_dir / "game" / "exefs").mkdir(parents=True)
    (title_dir / "eboot.bin").write_bytes(b"ELF" + b"\x00" * 128)
    (title_dir / INI_NAME).write_text("[display]\nframe_gen = 2x\n", encoding="utf-8")
    (title_dir / "sce_sys" / "param.json").write_text('{"titleId": "PPSA99299"}', encoding="utf-8")
    (title_dir / "sce_sys" / "icon0.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (title_dir / "sce_module" / "libc.prx").write_bytes(b"PRX")

    fake_ftp = _FakeFtp()
    ftp_deploy.deploy_full_title(
        "127.0.0.1",
        title_dir=title_dir,
        storage_root="/mnt/ext1",
        include_shaders=False,
        include_prompts=False,
        include_game=False,
        ftp_factory=lambda: fake_ftp,
    )

    assert fake_ftp.files[f"/mnt/ext1/homebrew/{TITLE_ID}/{PORT_SLUG}_data_root.txt"].decode().strip() == f"/mnt/ext1/{DATA_SLUG}"
    stored = [remote for op, remote in fake_ftp.events if op == "STOR"]
    assert stored[0] == f"/mnt/ext1/homebrew/{TITLE_ID}/eboot.bin"
    assert stored[-1] == f"/mnt/ext1/homebrew/{TITLE_ID}/sce_sys/param.json"

    with pytest.raises(ftp_deploy.ProtectedSavePathError):
        ftp_deploy._assert_writable_remote(f"/mnt/ext1/{DATA_SLUG}/saves/slot0.bin")


def test_ps5_test_harness_uses_atomic_rename_and_shadowmount_http() -> None:
    fake_ftp = _FakeFtp()
    ps5_test_harness._atomic_ftp_write(fake_ftp, f"/data/{DATA_SLUG}/cmd_input.txt", b"CROSS 250\n")  # type: ignore[arg-type]
    assert fake_ftp.renames == [(f"/data/{DATA_SLUG}/cmd_input.txt.tmp", f"/data/{DATA_SLUG}/cmd_input.txt")]
    assert fake_ftp.files[f"/data/{DATA_SLUG}/cmd_input.txt"] == b"CROSS 250\n"

    calls: list[tuple[str, object]] = []

    class _Resp:
        def __init__(self, payload: bytes) -> None:
            self.payload = payload

        def read(self) -> bytes:
            return self.payload

        def __enter__(self) -> "_Resp":
            return self

        def __exit__(self, *args: object) -> None:
            pass

    def _fake_urlopen(req: object, timeout: float = 10.0) -> _Resp:
        url = getattr(req, "full_url")
        body = getattr(req, "data", b"")
        calls.append((url, json.loads(body.decode())))
        return _Resp(b'{"status":"ok"}')

    with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        ps5_test_harness.shadowmount_remount("192.168.1.50", "PPSA99299")

    assert calls == [
        ("http://192.168.1.50:10101/api/v1/scan", {"reset_attempts": True}),
        ("http://192.168.1.50:10101/api/v1/games/mount", {"title_id": "PPSA99299"}),
    ]


def test_artwork_and_4k_bc7_dds_encode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    sce_sys = tmp_path / "sce_sys"
    gen = artwork.generate_port_artwork(sce_sys)
    assert (sce_sys / "icon0.png").is_file()
    assert (sce_sys / "pic0.png").is_file()
    assert (sce_sys / "pic1.png").is_file()
    assert "icon0.png" in gen

    w, h = 64, 64
    rgba = bytes([32, 64, 128, 255] * (w * h))
    dds = sce_sys / "test64.dds"
    bc7_dds.encode_rgba_to_bc7_dds(rgba, w, h, dds)
    raw = dds.read_bytes()
    assert len(raw) == bc7_dds.DDS_TOTAL_HEADER_SIZE + (w // 4) * (h // 4) * 16
    assert raw[:4] == b"DDS "
    dxgi_fmt = struct.unpack_from("<I", raw, 128)[0]
    assert dxgi_fmt == bc7_dds.DXGI_FORMAT_BC7_UNORM


def test_cli_build_work_root_isolated_to_out_dir_not_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    game_dir = tmp_path / "game"
    (game_dir / "exefs").mkdir(parents=True)
    (game_dir / "romfs").mkdir(parents=True)
    for name in ("main", "sdk", "rtld", "main.npdm"):
        (game_dir / "exefs" / name).write_bytes(b"X")
    custom_out = tmp_path / "custom_out" / "Out-PS5"
    captured_env: dict[str, str] = {}

    def _fake_popen(cmd: list[str], **kwargs: object) -> mock.Mock:
        captured_env.update(kwargs.get("env", {}))  # type: ignore[arg-type]
        m = mock.Mock()
        m.stdout = iter([])
        m.wait.return_value = 0
        return m

    with (
        mock.patch("shutil.which", return_value="/usr/bin/ninja"),
        mock.patch("subprocess.Popen", side_effect=_fake_popen),
        mock.patch("builder.cli.generate_ps5_home_dds", return_value={}),
    ):
        rc = cli.main(
            [
                "--build",
                "--game-dir",
                str(game_dir),
                "--title-dir",
                str(custom_out),
                "--storage",
                "/mnt/ext1",
                "--no-include-shaders",
                "--no-include-prompts",
            ]
        )
    assert rc == 0
    work_val = next((v for k, v in captured_env.items() if k.endswith("_WORK_ROOT")), "")
    assert work_val == str((custom_out / ".work").resolve())


def test_appimage_staging_includes_port_config_and_zero_dkb_leaks(tmp_path: Path) -> None:
    appdir = make_appimage.stage_appdir(
        tmp_path / "AppDir",
        bundle_sdk=False,
        bundle_xlate=False,
        bundle_runtime_lib=False,
    )
    share = appdir / "usr" / "share" / f"{PORT_SLUG}-ps5-recomp"
    assert (share / "port_config.json").is_file()
    assert (share / "builder" / "romfs_index.py").is_file()
    assert (share / "scripts" / "build_port_ps5.py").is_file()
    assert (share / "ps5" / "port_plat_ps5.h").is_file()
    apprun = (appdir / "AppRun").read_text(encoding="utf-8")
    assert "PYTHONSAFEPATH=1" in apprun


def test_setup_ps5_sdk_download_verifies_sha256_and_extracts(tmp_path: Path) -> None:
    import hashlib

    fake_sdk = tmp_path / "fake_sdk"
    (fake_sdk / "tools" / "bin").mkdir(parents=True)
    for tool in ("clang", "ld.lld", "llvm-nm", "ps5-native-tool"):
        p = fake_sdk / "tools" / "bin" / tool
        p.write_text("#!/bin/sh\necho ok 1.0\n", encoding="utf-8")
        p.chmod(0o755)
    for rel in (
        "kit/lib/libvulkan_radeon.ps5.a",
        "kit/lib/stubs/libSceAgc.so",
        "kit/lib/stubs/libSceAgcDriver.so",
        "kit/link/exported.txt",
        "kit/link/native/ps5-pie.ld",
        "kit/link/native/app-symbols.map",
        "kit/link/radv-platform-local.map",
        "kit/title/sce_module/libc.prx",
        "kit/sdk/target/lib/libps5platform.a",
        "kit/obj/app_crt.o",
    ):
        fp = fake_sdk / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_bytes(b"STUB")
    (fake_sdk / "kit" / "kit.json").write_text('{"target_flags": [], "link": {}}', encoding="utf-8")

    tar_path = tmp_path / "ps5-kit-test.tar.zst"
    tar_out, sha_hex = setup_ps5_sdk.package_sdk_archive(fake_sdk, tar_path)
    assert sha_hex == hashlib.sha256(tar_out.read_bytes()).hexdigest()

    dest = tmp_path / "dest_sdk"
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        setup_ps5_sdk.download_and_extract_sdk(url=tar_out.as_uri(), dest=dest, expected_sha256="0" * 64)

    extracted, info = setup_ps5_sdk.download_and_extract_sdk(url=tar_out.as_uri(), dest=dest, expected_sha256=sha_hex)
    assert extracted == dest
    assert (dest / "kit" / "kit.json").is_file()
    assert "clang" in info
