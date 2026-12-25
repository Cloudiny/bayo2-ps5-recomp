# bayo2-ps5-recomp — Port Contract, Rule 12b (Loose-Files Staging), and Rule 12c (Low-RAM/LPT) tests.
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(PROJECT_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import build_bayo2_ps5  # noqa: E402
import make_appimage  # noqa: E402
from builder import cli, ftp_deploy, wsl_entry  # noqa: E402


def test_port_config_headless_contract_flags() -> None:
    cfg = json.loads((PROJECT_ROOT / "port_config.json").read_text(encoding="utf-8"))
    assert cfg["has_gui"] is False
    assert cfg["headless"] is True
    assert cfg["default_res"] == "2560x1440"
    assert cfg["default_upscaler"] == "native"
    assert cfg["default_fps_cap"] == 60
    assert cfg["default_framegen"] == "off"
    assert cfg["default_fps_hud"] is True
    assert cfg["default_hud_pos"] == "top_right"
    assert cfg["supports_framegen"] is False
    assert cfg["supports_fps_hud"] is True
    assert cfg["supports_hud_position"] is True
    assert cfg["supports_mods"] is True
    assert cfg["gamebanana_game_id"] == 6745


def test_appdir_is_strictly_headless_without_gui_py(tmp_path: Path) -> None:
    appdir = make_appimage.stage_appdir(
        tmp_path / "AppDir",
        bundle_sdk=False,
        bundle_xlate=False,
        bundle_runtime_lib=False,
    )
    share = appdir / "usr" / "share" / "bayo2-ps5-recomp"
    assert not (share / "builder" / "gui.py").exists()
    apprun = (appdir / "AppRun").read_text(encoding="utf-8")
    assert "builder.gui" not in apprun
    assert 'exec python3 -m builder.cli "$@"' in apprun


def test_cli_arg_parser_supports_eboot_only() -> None:
    args = cli.build_arg_parser().parse_args(["--build", "--eboot-only", "--game-dir", "/tmp/game"])
    assert args.build is True
    assert args.eboot_only is True


def test_run_build_pipeline_loose_files_stages_complete_payload_and_hides_spv_in_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game_dir = tmp_path / "dump"
    (game_dir / "exefs").mkdir(parents=True)
    (game_dir / "romfs" / "sound").mkdir(parents=True)
    (game_dir / "exefs" / "main").write_bytes(b"NSO0main")
    (game_dir / "exefs" / "main.npdm").write_bytes(b"META")
    (game_dir / "romfs" / "data000.cpk").write_bytes(b"CPKDATA")
    (game_dir / "romfs" / "sound" / "bgm.wem").write_bytes(b"WEM")

    title_dir = tmp_path / "out" / "PPSA99205"
    commands: list[list[str]] = []

    def fake_run_logged(cmd, *, cwd, env=None, log_cb=None):
        commands.append(list(cmd))
        script_name = Path(cmd[1]).name
        if script_name == "build_bayo2_ps5.py":
            title_dir.mkdir(parents=True, exist_ok=True)
            (title_dir / "eboot.bin").write_bytes(b"FSELF")
            (title_dir / "sce_module").mkdir(parents=True, exist_ok=True)
            (title_dir / "sce_module" / "libc.prx").write_bytes(b"PRX")
            (title_dir / "sce_sys").mkdir(parents=True, exist_ok=True)
            (title_dir / "sce_sys" / "param.json").write_text("{}", encoding="utf-8")
        elif script_name == "prepare_bayo2_shaders.py":
            out_idx = cmd.index("--out") + 1
            out_dir = Path(cmd[out_idx])
            (out_dir / "spv").mkdir(parents=True, exist_ok=True)
            (out_dir / "spv" / "0001.spv").write_bytes(b"SPV")
            (out_dir / "shader-cache.pack").write_bytes(b"B2SPACK1")
        elif script_name == "gen_ps5_ini.py":
            out_idx = cmd.index("--out") + 1
            Path(cmd[out_idx]).write_text("[video]\n", encoding="utf-8")

    monkeypatch.setattr(cli, "_run_logged", fake_run_logged)
    monkeypatch.setattr(cli, "generate_port_artwork", lambda dst, options=None: {})
    monkeypatch.setattr(cli, "generate_ps5_home_dds", lambda dst, options=None: {})
    import prepare_bayo2_shaders

    monkeypatch.setattr(prepare_bayo2_shaders, "compile_prewarm_tool", lambda _d: tmp_path / "prewarm")

    eboot = cli.run_build_pipeline(
        game_dir=game_dir,
        title_dir=title_dir,
        include_prompts=False,
        include_shaders=True,
        build_ffpkg_out=None,
        eboot_only=False,
    )
    assert eboot == title_dir / "eboot.bin"
    # Rule 12b: complete loose-files payload staged in title_dir
    assert (title_dir / "game" / "exefs" / "main").read_bytes() == b"NSO0main"
    assert (title_dir / "game" / "romfs" / "data000.cpk").read_bytes() == b"CPKDATA"
    assert (title_dir / "game" / "romfs" / "sound" / "bgm.wem").read_bytes() == b"WEM"
    assert (title_dir / "shader-cache" / "shader-cache.pack").read_bytes() == b"B2SPACK1"
    # Intermediate loose spv/*.spv stay inside .work/, never in title_dir/shader-cache/
    assert not (title_dir / "shader-cache" / "spv").exists()
    assert (title_dir / ".work" / "shader-cache-stage" / "spv" / "0001.spv").is_file()

    # ftp_deploy plans staged loose romfs directly without requiring external game_dir
    _dirs, plan = ftp_deploy._build_full_upload_plan(
        title_dir,
        storage_root="/mnt/ext1",
        stage_dir=tmp_path / "ftp_stage",
        include_shaders=True,
        include_prompts=False,
        include_game=True,
    )
    remotes = [r for _, r in plan]
    assert "/mnt/ext1/bayo2-ps5/game/romfs/data000.cpk" in remotes
    assert "/mnt/ext1/bayo2-ps5/shader-cache/shader-cache.pack" in remotes
    assert not any(r.endswith(".spv") for r in remotes)


def test_run_build_pipeline_eboot_only_skips_shaders_romfs_prompts_and_ffpkg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game_dir = tmp_path / "dump"
    (game_dir / "exefs").mkdir(parents=True)
    (game_dir / "romfs").mkdir(parents=True)
    (game_dir / "exefs" / "main").write_bytes(b"NSO0main")
    (game_dir / "romfs" / "data000.cpk").write_bytes(b"CPKDATA")

    title_dir = tmp_path / "out" / "PPSA99205"
    ran_scripts: list[str] = []
    ffpkg_called = False
    prompts_called = False

    def fake_run_logged(cmd, *, cwd, env=None, log_cb=None):
        script_name = Path(cmd[1]).name
        ran_scripts.append(script_name)
        if script_name == "build_bayo2_ps5.py":
            title_dir.mkdir(parents=True, exist_ok=True)
            (title_dir / "eboot.bin").write_bytes(b"FSELF")
        elif script_name == "gen_ps5_ini.py":
            out_idx = cmd.index("--out") + 1
            Path(cmd[out_idx]).write_text("[video]\n", encoding="utf-8")

    def fail_ffpkg(*_a, **_kw):
        nonlocal ffpkg_called
        ffpkg_called = True

    def fail_prompts(*_a, **_kw):
        nonlocal prompts_called
        prompts_called = True

    monkeypatch.setattr(cli, "_run_logged", fake_run_logged)
    monkeypatch.setattr(cli, "generate_port_artwork", lambda dst, options=None: {})
    monkeypatch.setattr(cli, "generate_ps5_home_dds", lambda dst, options=None: {})
    monkeypatch.setattr(cli, "build_ffpkg", fail_ffpkg)
    monkeypatch.setattr(cli, "ensure_default_ps_prompts_mod", fail_prompts)

    eboot = cli.run_build_pipeline(
        game_dir=game_dir,
        title_dir=title_dir,
        include_prompts=True,
        include_shaders=True,
        build_ffpkg_out=tmp_path / "out" / "PPSA99205.ffpkg",
        eboot_only=True,
    )
    assert eboot == title_dir / "eboot.bin"
    assert "prepare_bayo2_shaders.py" not in ran_scripts
    assert not ffpkg_called
    assert not prompts_called
    assert not (title_dir / "game").exists()


def test_wsl_entry_dispatch_passes_eboot_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "marker"
    marker.write_text(wsl_entry.MARKER, encoding="ascii")
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    game_dir = tmp_path / "dump"
    (game_dir / "exefs").mkdir(parents=True)
    (game_dir / "romfs").mkdir(parents=True)
    title_dir = tmp_path / "out" / "PPSA99205"

    captured: dict = {}

    monkeypatch.setattr(wsl_entry, "IMAGE_MARKER_PATH", marker)
    monkeypatch.setattr(wsl_entry.platform, "release", lambda: "6.6.87-microsoft-standard-WSL2")
    monkeypatch.setattr(wsl_entry.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(wsl_entry, "convert", lambda _d, p: str(p))
    monkeypatch.setattr(wsl_entry.shutil, "which", lambda _t: "/usr/bin/tool")
    monkeypatch.setattr(wsl_entry.subprocess, "check_output", lambda *_a, **_kw: "Microsoft.NETCore.App 8.0.0")
    monkeypatch.setattr(wsl_entry, "verify_ps5_sdk", lambda _p: None)
    monkeypatch.setattr(wsl_entry.game_source, "resolve_game_source", lambda p, **_kw: Path(p))

    def fake_pipeline(**kwargs):
        captured.update(kwargs)
        return title_dir / "eboot.bin"

    monkeypatch.setattr(wsl_entry.cli, "run_build_pipeline", fake_pipeline)

    res = wsl_entry.dispatch(
        "build",
        {
            "sdk_dir": str(sdk),
            "game_dir": str(game_dir),
            "title_dir": str(title_dir),
            "eboot_only": True,
            "pack_ffpkg": True,
            "out_ffpkg": str(tmp_path / "out.ffpkg"),
            "include_shaders": True,
            "include_prompts": True,
            "future_unknown_hub_option": "ignored-safely",
        },
    )
    assert res == str(title_dir / "eboot.bin")
    assert captured["eboot_only"] is True
    assert captured["include_shaders"] is False
    assert captured["include_prompts"] is False
    assert captured["build_ffpkg_out"] is None


def test_rule12c_default_jobs_caps_by_memavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    meminfo = tmp_path / "meminfo"
    # 4096 MiB available, 1024 MiB reserve => 3072 MiB usable => 3072 // 768 = 4 jobs
    meminfo.write_text("MemTotal:       16384000 kB\nMemAvailable:    4194304 kB\n", encoding="ascii")
    monkeypatch.setattr(build_bayo2_ps5.os, "cpu_count", lambda: 16)
    assert build_bayo2_ps5.default_jobs(budget_mib=768, reserve_mib=1024, meminfo_path=meminfo) == 4

    # High RAM (32 GiB available) caps at CPU count (6)
    meminfo.write_text("MemAvailable:   33554432 kB\n", encoding="ascii")
    monkeypatch.setattr(build_bayo2_ps5.os, "cpu_count", lambda: 6)
    assert build_bayo2_ps5.default_jobs(budget_mib=768, reserve_mib=1024, meminfo_path=meminfo) == 6

    # Very low RAM still returns at least 1 worker
    meminfo.write_text("MemAvailable:     524288 kB\n", encoding="ascii")
    assert build_bayo2_ps5.default_jobs(budget_mib=768, reserve_mib=1024, meminfo_path=meminfo) == 1


def test_rule12c_compile_ps5_objects_uses_lpt_order_and_deterministic_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gen_dir = tmp_path / "gen_eh"
    gen_dir.mkdir()
    (gen_dir / "a_small.c").write_bytes(b"x" * 100)
    (gen_dir / "b_huge.c").write_bytes(b"x" * 50_000)
    (gen_dir / "c_medium.c").write_bytes(b"x" * 5_000)

    submitted_order: list[str] = []

    def fake_run(cmd, **_kw):
        src_idx = cmd.index("-c") + 1
        submitted_order.append(Path(cmd[src_idx]).name)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(build_bayo2_ps5, "collect_ps5_runtime_sources", lambda *_a, **_kw: [])
    monkeypatch.setattr(build_bayo2_ps5.subprocess, "run", fake_run)

    objs = build_bayo2_ps5.compile_ps5_objects(
        sdk_dir=tmp_path / "sdk",
        work_root=tmp_path / ".work",
        stage_inc=tmp_path / "inc",
        upstream_work=tmp_path / "up",
        gen_eh_dir=gen_dir,
        jobs=1,
        va_mode="primary",
    )
    # LPT: largest files compiled first
    gen_order = [n for n in submitted_order if n != "ps5_static_eh_bind.c"]
    assert gen_order == ["b_huge.c", "c_medium.c", "a_small.c"]
    # Returned object list stays deterministic (alphabetical gen order + static shim)
    assert [o.name for o in objs[:3]] == ["a_small.o", "b_huge.o", "c_medium.o"]


def test_shader_workers_capped_by_memavailable_and_env_and_retry_on_sigkill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import prepare_bayo2_shaders
    import prepare_ps5_shaders

    meminfo = tmp_path / "meminfo"
    # ~6.9 GiB available -> 7065 MiB // 1843 = 3 workers
    meminfo.write_text("MemAvailable:    7234560 kB\n", encoding="ascii")
    t_cnt, p_cnt = prepare_ps5_shaders._resolve_shader_worker_counts(12, env={}, meminfo_path=meminfo)
    assert p_cnt == 3
    assert t_cnt == 6

    # PS5_SHADER_WORKERS=2 caps both threads and workers
    t_cnt2, p_cnt2 = prepare_ps5_shaders._resolve_shader_worker_counts(
        12, env={"PS5_SHADER_WORKERS": "2"}, meminfo_path=meminfo
    )
    assert (t_cnt2, p_cnt2) == (2, 2)

    assert prepare_bayo2_shaders.resolve_shader_jobs(8, env={}, meminfo_path=meminfo) == 3
    assert (
        prepare_bayo2_shaders.resolve_shader_jobs(8, env={"PS5_SHADER_WORKERS": "2"}, meminfo_path=meminfo)
        == 2
    )

    # SIGKILL (-9) on multi-worker run triggers automatic single-worker retry
    calls: list[list[str]] = []

    def fake_run(cmd, **_kw):
        calls.append(list(cmd))
        if len(calls) == 1:
            return SimpleNamespace(returncode=-9, stdout="", stderr="Killed")
        out_spv_dir = Path(cmd[cmd.index("--out") + 1])
        out_spv_dir.mkdir(parents=True, exist_ok=True)
        # Minimal valid SPIR-V header: magic, version 1.0, generator 0, bound 1, schema 0
        (out_spv_dir / "0123456789abcdef_0.spv").write_bytes(
            b"".join(w.to_bytes(4, "little") for w in (0x07230203, 0x00010000, 0, 1, 0))
        )
        return SimpleNamespace(returncode=0, stdout="OK", stderr="")

    monkeypatch.setattr(prepare_bayo2_shaders, "compile_prewarm_tool", lambda _d: tmp_path / "prewarm")
    monkeypatch.setattr(prepare_bayo2_shaders, "scan_cpk_and_exefs", lambda _r, _e, _s: [tmp_path / "a.bnsh"])
    monkeypatch.setattr(prepare_bayo2_shaders, "resolve_shader_jobs", lambda _j: 3)
    monkeypatch.setattr(prepare_bayo2_shaders, "validate_spirv_bytes", lambda _b: True)
    monkeypatch.setattr(prepare_bayo2_shaders.subprocess, "run", fake_run)

    report = prepare_bayo2_shaders.prepare_bayo2_shaders(
        romfs_dir=tmp_path,
        out_dir=tmp_path / "out",
        jobs=3,
    )
    assert report["packed_shaders"] == 1
    assert len(calls) == 2
    assert "--jobs" in calls[0] and calls[0][calls[0].index("--jobs") + 1] == "3"
    assert "--jobs" in calls[1] and calls[1][calls[1].index("--jobs") + 1] == "1"


def test_prepare_bayo2_shaders_fails_fast_on_empty_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import prepare_bayo2_shaders

    monkeypatch.setattr(prepare_bayo2_shaders, "compile_prewarm_tool", lambda _d: tmp_path / "prewarm")
    monkeypatch.setattr(prepare_bayo2_shaders, "scan_cpk_and_exefs", lambda _r, _e, _s: [tmp_path / "a.bnsh"])
    monkeypatch.setattr(prepare_bayo2_shaders, "resolve_shader_jobs", lambda _j: 1)
    monkeypatch.setattr(
        prepare_bayo2_shaders.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    with pytest.raises(RuntimeError, match="0 valid SPIR-V"):
        prepare_bayo2_shaders.prepare_bayo2_shaders(
            romfs_dir=tmp_path,
            out_dir=tmp_path / "out_empty",
            jobs=1,
        )
