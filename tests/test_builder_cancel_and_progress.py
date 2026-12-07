"""Unit tests for builder cancellation, progress parsing, and ffpkg symlink guard."""
from pathlib import Path
import pytest

from builder.build_cancel import CancelRequest
from builder.ffpkg import _link_or_copy_tree
from builder.progress_detail import detail_from_message, make_nup_progress


def test_ffpkg_rejects_broken_symlink(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    (src / "broken.bin").symlink_to(tmp_path / "does_not_exist.bin")
    with pytest.raises(FileNotFoundError, match="Unresolvable symbolic link"):
        _link_or_copy_tree(src, dst)


@pytest.mark.parametrize("mode", ["keep", "discard"])
def test_cancel_request_atomic_bind_and_finish(tmp_path: Path, mode: str) -> None:
    req = CancelRequest()
    marker = tmp_path / "cancel.flag"
    assert not req.requested()
    assert req.request(mode)
    assert not req.request("keep")
    req.bind(marker)
    assert marker.read_text(encoding="ascii") == mode
    assert req.requested()
    assert not req.finish_build()


def test_cancel_request_finish_closes_window() -> None:
    req = CancelRequest()
    assert req.finish_build()
    assert not req.request("discard")


def test_detail_from_message_and_nup_progress() -> None:
    assert detail_from_message("[detail] 5/10 Extracting") == (5, 10, "Extracting")
    assert detail_from_message("[cc] 12/56 nvn_core.c") == (12, 56, "Cross-compilation: [cc] 12/56 nvn_core.c")
    assert detail_from_message("[3/7] Compiling shaders") == (0, 0, "Stage 3/7: Compiling shaders")
    assert detail_from_message("ordinary log line") is None

    lines: list[str] = []
    now = [0.0]
    cb = make_nup_progress(lines.append, clock=lambda: now[0])
    now[0] = 2.0
    cb(1024 * 1024, 4 * 1024 * 1024)
    assert len(lines) == 1
    assert "[detail] 1048576/4194304" in lines[0]
