# SPDX-License-Identifier: GPL-3.0-or-later
"""TDD tests for offline Maxwell -> GLSL -> SPIR-V shader prewarm and B2SPACK1 PS5 lookup."""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PS5_CLANG = REPO_ROOT / "third_party" / "ps5-sdk" / "tools" / "bin" / "clang"
PS5_NM = REPO_ROOT / "third_party" / "ps5-sdk" / "tools" / "bin" / "llvm-nm"
PS5_SYSROOT = REPO_ROOT / "third_party" / "ps5-sdk" / "kit" / "sdk"
PS5_TARGET_INC = PS5_SYSROOT / "target" / "include"

VK_GLSLANG_PS5 = REPO_ROOT / "ps5" / "vk_glslang_ps5.c"
PREWARM_C = REPO_ROOT / "scripts" / "bayo2_shader_prewarm.c"
MX_TRANSLATE_C = REPO_ROOT / "third_party" / "upstream" / "runtime" / "mx_translate.c"
VARIANTS_TSV = REPO_ROOT / "docs" / "bayo2_shader_variants.tsv"


def _minimal_spirv(func_id: int = 3, extra_const: int | None = None) -> bytes:
    """Return a minimal valid SPIR-V 1.0 binary with one entry-point function."""
    words = [
        0x07230203,
        0x00010000,
        0,
        6,
        0,
        0x00020011,
        1,  # OpCapability Shader
        0x0003000E,
        0,
        1,  # OpMemoryModel Logical GLSL450
        0x0005000F,
        0,
        func_id,
        0x6E69616D,
        0,  # OpEntryPoint Vertex %func_id "main"
        0x00020013,
        1,  # OpTypeVoid %1
        0x00030021,
        2,
        1,  # OpTypeFunction %2 %1
    ]
    if extra_const is not None:
        words.extend([0x00040015, 4, 32, 0])  # OpTypeInt %4 32 0
        words.extend([0x0004002B, 4, 5, extra_const & 0xFFFFFFFF])  # OpConstant %4 %5 val
    words.extend(
        [
            0x00050036,
            1,
            func_id,
            0,
            2,  # OpFunction %1 %func_id None %2
            0x000200F8,
            4 if extra_const is None else 6,  # OpLabel
            0x000100FD,  # OpReturn
            0x00010038,  # OpFunctionEnd
        ]
    )
    if extra_const is not None:
        words[3] = 7  # bound
    return struct.pack(f"<{len(words)}I", *words)


def _minimal_maxwell_stage(stage: int) -> bytes:
    """Build a minimal Maxwell shader blob accepted by mx_translate()."""
    sched = 0x0000000000000000
    exit_insn = 0xE30000000007000F  # EXIT (PT, AL)
    if stage == 5:
        return struct.pack("<QQ", sched, exit_insn)
    hdr = bytearray(0x50)
    if stage == 1:
        # Fragment shader needs omap at +0x48 (at least RT0 RGBA = 0xF) or empty
        struct.pack_into("<I", hdr, 0x48, 0x0000000F)
    return bytes(hdr) + struct.pack("<QQ", sched, exit_insn)


def test_validate_spirv_bytes_accepts_valid_and_rejects_corrupt() -> None:
    from scripts.prepare_bayo2_shaders import validate_spirv_bytes

    valid = _minimal_spirv()
    assert validate_spirv_bytes(valid) is True

    # Empty, truncated, unaligned
    assert validate_spirv_bytes(b"") is False
    assert validate_spirv_bytes(valid[:16]) is False
    assert validate_spirv_bytes(valid + b"\x00") is False

    # Wrong magic
    assert validate_spirv_bytes(struct.pack("<I", 0xDEADBEEF) + valid[4:]) is False

    # Bound == 0 and huge bound
    w = list(struct.unpack(f"<{len(valid) // 4}I", valid))
    bad_bound0 = list(w)
    bad_bound0[3] = 0
    assert validate_spirv_bytes(struct.pack(f"<{len(bad_bound0)}I", *bad_bound0)) is False

    bad_bound_hi = list(w)
    bad_bound_hi[3] = 1 << 23
    assert validate_spirv_bytes(struct.pack(f"<{len(bad_bound_hi)}I", *bad_bound_hi)) is False

    # Non-zero schema
    bad_schema = list(w)
    bad_schema[4] = 1
    assert validate_spirv_bytes(struct.pack(f"<{len(bad_schema)}I", *bad_schema)) is False

    # Truncated instruction / missing OpFunctionEnd
    assert validate_spirv_bytes(valid[:-4]) is False
    # Zero word-count instruction
    bad_wc = list(w)
    bad_wc[-1] = 0x00000038
    assert validate_spirv_bytes(struct.pack(f"<{len(bad_wc)}I", *bad_wc)) is False

    # Unbalanced OpFunction (duplicate OpFunction without OpFunctionEnd)
    unbalanced = valid[:-4] + struct.pack("<5II", 0x00050036, 1, 9, 0, 2, 0x00010038)
    assert validate_spirv_bytes(unbalanced) is False

    # Extra OpFunctionEnd without OpFunction
    extra_end = valid + struct.pack("<I", 0x00010038)
    assert validate_spirv_bytes(extra_end) is False


def test_fnv1a_64_known_vectors() -> None:
    from scripts.prepare_bayo2_shaders import fnv1a_64

    assert fnv1a_64(b"") == 0xCBF29CE484222325
    assert fnv1a_64(b"a") == 0xAF63DC4C8601EC8C
    assert fnv1a_64(b"foobar") == 0x85944171F73967E8
    assert fnv1a_64("foobar") == 0x85944171F73967E8


def test_b2spack1_roundtrip_sorting_atomic_and_lookup(tmp_path: Path) -> None:
    from scripts.prepare_bayo2_shaders import fnv1a_64, lookup_b2spack1, pack_b2spack1

    glsl_v = "#version 460\nvoid main() { gl_Position = vec4(0.0); }\n"
    glsl_f = "#version 460\nlayout(location=0) out vec4 o; void main() { o = vec4(1.0); }\n"
    glsl_c = "#version 460\nlayout(local_size_x=1) in; void main() {}\n"
    glsl_shared = "#version 460\nvoid main() { /* shared */ }\n"

    spv_v = _minimal_spirv(extra_const=1)
    spv_f = _minimal_spirv(extra_const=2)
    spv_c = _minimal_spirv(extra_const=3)
    spv_s0 = _minimal_spirv(extra_const=4)
    spv_s1 = _minimal_spirv(extra_const=5)

    out_pack = tmp_path / "shader-cache" / "shader-cache.pack"
    # Deliberately pass unsorted entries, including same GLSL source on stage 1 before stage 0
    entries = [
        (glsl_f, 1, spv_f),
        (glsl_shared, 1, spv_s1),
        (glsl_c, 5, spv_c),
        (glsl_v, 0, spv_v),
        (glsl_shared, 0, spv_s0),
    ]
    count, total_size = pack_b2spack1(entries, out_pack)
    assert count == 5
    assert out_pack.is_file()
    assert out_pack.stat().st_size == total_size
    # Ensure atomic write left no hidden temp directories behind
    siblings = [p.name for p in out_pack.parent.iterdir()]
    assert siblings == ["shader-cache.pack"]

    raw = out_pack.read_bytes()
    magic, hdr_count, flags = struct.unpack_from("<8sII", raw, 0)
    assert magic == b"B2SPACK1"
    assert hdr_count == 5
    assert flags == 0

    # Verify index is strictly sorted by (hash64, stage) and offsets are contiguous
    keys = []
    expected_off = 16 + 5 * 24
    for i in range(5):
        h64, stg, sz, off = struct.unpack_from("<QIIQ", raw, 16 + i * 24)
        keys.append((h64, stg))
        assert off == expected_off
        assert (sz & 3) == 0
        expected_off += sz
    assert keys == sorted(keys)
    assert expected_off == len(raw)

    # Round-trip lookup
    assert lookup_b2spack1(out_pack, 0, glsl_v) == spv_v
    assert lookup_b2spack1(out_pack, 1, glsl_f) == spv_f
    assert lookup_b2spack1(out_pack, 5, glsl_c) == spv_c
    assert lookup_b2spack1(out_pack, 0, glsl_shared) == spv_s0
    assert lookup_b2spack1(out_pack, 1, glsl_shared) == spv_s1
    assert lookup_b2spack1(out_pack, 5, glsl_shared) is None
    assert lookup_b2spack1(out_pack, 0, "nonexistent") is None
    assert fnv1a_64(glsl_v) in {k[0] for k in keys}

    # Invalid SPIR-V must be rejected by pack_b2spack1
    with pytest.raises(ValueError):
        pack_b2spack1([(glsl_v, 0, b"BAD!")], tmp_path / "bad.pack")


def test_prepare_bayo2_shaders_pythonsafepath_and_upstream_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import prepare_bayo2_shaders

    monkeypatch.setenv("PYTHONSAFEPATH", "1")
    monkeypatch.setenv("PYTHONPATH", "/existing/path")
    env = prepare_bayo2_shaders._upstream_python_env(tmp_path / "scripts")
    assert "PYTHONSAFEPATH" not in env
    assert env["PYTHONPATH"].startswith(str((tmp_path / "scripts").resolve()) + os.pathsep)

    cpk_mod, pgdat_mod = prepare_bayo2_shaders.import_upstream_archive_modules()
    assert hasattr(cpk_mod, "Cpk")
    assert hasattr(pgdat_mod, "entries")


def test_variants_tsv_exists_with_legal_header() -> None:
    assert VARIANTS_TSV.is_file(), f"Missing {VARIANTS_TSV}"
    lines = VARIANTS_TSV.read_text(encoding="utf-8").splitlines()
    assert len(lines) >= 1
    assert lines[0] == "code_hash\tstage\tdeps_json"


def test_vk_glslang_ps5_cross_compiles_and_exports_symbols(tmp_path: Path) -> None:
    assert VK_GLSLANG_PS5.is_file(), f"Missing {VK_GLSLANG_PS5}"
    assert PS5_CLANG.is_file(), f"Missing PS5 clang at {PS5_CLANG}"

    obj_path = tmp_path / "vk_glslang_ps5.o"
    cmd = [
        str(PS5_CLANG),
        "-target",
        "x86_64-sie-ps5",
        "-isysroot",
        str(PS5_SYSROOT),
        "-I",
        str(PS5_TARGET_INC),
        "-I",
        str(REPO_ROOT / "ps5"),
        "-D__PROSPERO__",
        "-include",
        str(REPO_ROOT / "ps5" / "bayo2_ps5_compat.h"),
        "-O2",
        "-Wall",
        "-Wextra",
        "-Werror=implicit-function-declaration",
        "-c",
        str(VK_GLSLANG_PS5),
        "-o",
        str(obj_path),
    ]
    assert "/usr/include" not in " ".join(cmd)

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"PS5 compile failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert "warning:" not in res.stderr.lower(), f"Compiler warnings:\n{res.stderr}"
    assert obj_path.is_file()
    assert obj_path.read_bytes()[:4] == b"\x7fELF"

    def _syms(flag: str) -> set[str]:
        nm = subprocess.run([str(PS5_NM), flag, str(obj_path)], capture_output=True, text=True, check=True)
        return {line.split()[-1] for line in nm.stdout.splitlines() if line.strip()}

    defined = _syms("--defined-only")
    assert {"ssbu_glsl_to_spirv", "ssbu_spirv_free"}.issubset(defined)

    undef = _syms("--undefined-only")
    assert "pread" in undef
    for forbidden in ("glslang_initialize_process", "glslang_shader_create", "shaderc_compiler_initialize"):
        assert forbidden not in undef

    text = VK_GLSLANG_PS5.read_text(encoding="utf-8")
    assert "B2SPACK1" in text
    assert "/shader-cache/shader-cache.pack" in text
    assert "/app0/shader-cache/shader-cache.pack" in text
    assert "pread(" in text


def test_vk_glslang_ps5_host_runtime_parity_with_b2spack1(tmp_path: Path) -> None:
    """Compile ps5/vk_glslang_ps5.c on host and verify C<->Python B2SPACK1 FNV-1a lookup parity."""
    from scripts.prepare_bayo2_shaders import pack_b2spack1

    host_clang = shutil.which("clang")
    assert host_clang, "Host clang is required for C<->Python B2SPACK1 parity test"

    data_root = tmp_path / "ps5_data"
    pack_path = data_root / "shader-cache" / "shader-cache.pack"
    glsl_vs = "#version 460\nvoid main() { gl_Position = vec4(0.0, 0.0, 0.0, 1.0); }\n"
    glsl_fs = "#version 460\nlayout(location=0) out vec4 frag0;\nvoid main() { frag0 = vec4(1.0); }\n"
    glsl_cs = "#version 460\nlayout(local_size_x=1) in;\nvoid main() {}\n"
    spv_vs = _minimal_spirv(extra_const=11)
    spv_fs = _minimal_spirv(extra_const=22)
    spv_cs = _minimal_spirv(extra_const=33)
    pack_b2spack1([(glsl_vs, 0, spv_vs), (glsl_fs, 1, spv_fs), (glsl_cs, 5, spv_cs)], pack_path)

    harness_c = tmp_path / "harness.c"
    harness_c.write_text(
        """
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

int ssbu_glsl_to_spirv(int stage, const char *src, uint32_t **words, size_t *count, char *log, size_t log_size);
void ssbu_spirv_free(uint32_t *words);

static const char *g_root = NULL;
const char *port_ps5_data_root(void) { return g_root; }

static int check_hit(int stage, const char *src, const char *expected_path) {
    uint32_t *words = NULL;
    size_t count = 0;
    char log[256];
    int ok = ssbu_glsl_to_spirv(stage, src, &words, &count, log, sizeof(log));
    if (!ok || !words || count == 0) {
        fprintf(stderr, "hit failed stage=%d log=%s\\n", stage, log);
        return 1;
    }
    FILE *fp = fopen(expected_path, "rb");
    if (!fp) return 2;
    fseek(fp, 0, SEEK_END);
    long n = ftell(fp);
    fseek(fp, 0, SEEK_SET);
    uint8_t *exp = malloc((size_t)n);
    fread(exp, 1, (size_t)n, fp);
    fclose(fp);
    int diff = ((size_t)n != count * 4) || memcmp(exp, words, (size_t)n) != 0;
    free(exp);
    ssbu_spirv_free(words);
    return diff ? 3 : 0;
}

int main(int argc, char **argv) {
    g_root = argv[1];
    if (check_hit(0, argv[2], argv[5])) return 10;
    if (check_hit(1, argv[3], argv[6])) return 11;
    if (check_hit(5, argv[4], argv[7])) return 12;

    uint32_t *words = NULL;
    size_t count = 0;
    char log[256] = {0};
    if (ssbu_glsl_to_spirv(0, "#version 460\\n// missing", &words, &count, log, sizeof(log)) != 0) return 13;
    if (log[0] == '\\0') return 14;
    if (ssbu_glsl_to_spirv(2, argv[2], &words, &count, log, sizeof(log)) != 0) return 15;
    if (log[0] == '\\0') return 16;
    return 0;
}
""",
        encoding="utf-8",
    )

    exp_v = tmp_path / "v.spv"
    exp_f = tmp_path / "f.spv"
    exp_c = tmp_path / "c.spv"
    exp_v.write_bytes(spv_vs)
    exp_f.write_bytes(spv_fs)
    exp_c.write_bytes(spv_cs)

    bin_path = tmp_path / "harness"
    comp = subprocess.run(
        [
            host_clang,
            "-O2",
            "-Wall",
            "-Wextra",
            str(VK_GLSLANG_PS5),
            str(harness_c),
            "-lpthread",
            "-o",
            str(bin_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert comp.returncode == 0, f"Host compile failed:\n{comp.stderr}"

    run = subprocess.run(
        [str(bin_path), str(data_root), glsl_vs, glsl_fs, glsl_cs, str(exp_v), str(exp_f), str(exp_c)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, f"Parity harness failed rc={run.returncode}: {run.stderr}"


def test_bayo2_shader_prewarm_end_to_end_maxwell_to_b2spack1(tmp_path: Path) -> None:
    """Compile bayo2_shader_prewarm.c + mx_translate.c and run Maxwell -> GLSL -> SPIR-V -> B2SPACK1."""
    from scripts.prepare_bayo2_shaders import compile_prewarm_tool, lookup_b2spack1, pack_b2spack1, validate_spirv_bytes

    assert PREWARM_C.is_file(), f"Missing {PREWARM_C}"
    assert MX_TRANSLATE_C.is_file(), f"Missing {MX_TRANSLATE_C}"

    tool_bin = compile_prewarm_tool(tmp_path / "bin")
    assert tool_bin.is_file()

    spv_out = tmp_path / "spv_out"
    spv_out.mkdir()

    packed_entries = []
    for stage in (0, 1, 5):
        code_file = tmp_path / f"stage_{stage}.bin"
        code_file.write_bytes(_minimal_maxwell_stage(stage))
        res = subprocess.run(
            [
                str(tool_bin),
                "--stage",
                str(stage),
                "--code",
                str(code_file),
                "--out",
                str(spv_out),
                "--dump-glsl",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"prewarm failed for stage {stage}:\n{res.stderr}\n{res.stdout}"
        spvs = list(spv_out.glob(f"*_{stage}.spv"))
        assert len(spvs) == 1, f"Expected 1 .spv for stage {stage}, got {spvs}"
        spv_bytes = spvs[0].read_bytes()
        assert validate_spirv_bytes(spv_bytes)
        glsl_path = spvs[0].with_suffix(".glsl")
        assert glsl_path.is_file()
        glsl_text = glsl_path.read_text(encoding="utf-8")
        packed_entries.append((glsl_text, stage, spv_bytes))

    pack_path = tmp_path / "shader-cache.pack"
    count, _ = pack_b2spack1(packed_entries, pack_path)
    assert count == 3
    for glsl_text, stage, spv_bytes in packed_entries:
        assert lookup_b2spack1(pack_path, stage, glsl_text) == spv_bytes

    # Also verify --pack-only CLI and --batch TSV mode on bayo2_shader_prewarm
    batch_tsv = tmp_path / "jobs.tsv"
    batch_tsv.write_text(
        "kind\tstage\tcode_path\tcdata_path\tint_attrs\tsint_attrs\tint_tex\tsint_tex\tforce_out\tscreen_scale\n"
        f"raw\t0\t{tmp_path / 'stage_0.bin'}\t-\t0\t0\t0\t0\t0\t0\n"
        f"raw\t1\t{tmp_path / 'stage_1.bin'}\t-\t0\t0\t0\t0\t0\t0\n",
        encoding="utf-8",
    )
    batch_out = tmp_path / "batch_spv"
    batch_res = subprocess.run(
        [str(tool_bin), "--batch", str(batch_tsv), "--jobs", "2", "--out", str(batch_out)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert batch_res.returncode == 0, batch_res.stderr
    assert len(list(batch_out.glob("*.spv"))) == 2

    from scripts import prepare_bayo2_shaders

    cli_pack = tmp_path / "cli_out" / "shader-cache.pack"
    assert prepare_bayo2_shaders.main(["--pack-only", str(batch_out), "--out", str(cli_pack)]) == 0
    assert cli_pack.is_file()
    raw_cli = cli_pack.read_bytes()
    assert raw_cli[:8] == b"B2SPACK1"
    assert struct.unpack_from("<I", raw_cli, 8)[0] == 2


def test_nso0_bnsh_scan_and_variants_tsv_parsing(tmp_path: Path) -> None:
    """Verify NSO0 segment extraction, BNSH block scanner, and variants TSV loader."""
    from scripts.prepare_bayo2_shaders import (
        extract_nso0_segments,
        find_bnsh_containers,
        load_variants_tsv,
    )

    # Synthetic minimal BNSH block with grsc header
    bnsh = bytearray(0x80)
    bnsh[0:4] = b"BNSH"
    bnsh[0x0C:0x0E] = b"\xFF\xFE"
    struct.pack_into("<I", bnsh, 0x14, 0x40 << 16)
    struct.pack_into("<I", bnsh, 0x1C, 0x80)
    bnsh[0x40:0x44] = b"grsc"

    # Embed inside uncompressed NSO0 .rodata segment
    rodata = b"\x00" * 16 + bytes(bnsh) + b"\x00" * 16
    nso = bytearray(0x100)
    nso[0:4] = b"NSO0"
    struct.pack_into("<3I", nso, 0x20, 0x100, 0, len(rodata))
    struct.pack_into("<I", nso, 0x64, len(rodata))
    nso_path = tmp_path / "main"
    nso_path.write_bytes(bytes(nso) + rodata)

    segs = extract_nso0_segments(nso_path)
    assert len(segs) == 1
    found = find_bnsh_containers(segs[0])
    assert len(found) == 1
    assert found[0] == bytes(bnsh)

    tsv = tmp_path / "variants.tsv"
    tsv.write_text(
        'code_hash\tstage\tdeps_json\n'
        'deadbeef\t1\t{"int_tex": 3, "screen_scale": 1}\n',
        encoding="utf-8",
    )
    loaded = load_variants_tsv(tsv)
    assert loaded == {"deadbeef": [{"stage": 1, "deps": {"int_tex": 3, "screen_scale": 1}}]}
