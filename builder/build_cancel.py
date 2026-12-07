"""Thread-safe cancellation request shared by GUI and build backends (e.g. WSL2)."""
from pathlib import Path
from threading import Lock

CANCELLED_PREFIX = "PS5_BUILD_CANCELLED "


class BuildCancelled(Exception):
    pass


class CancelRequest:
    def __init__(self) -> None:
        self._lock = Lock()
        self._mode: str | None = None
        self._path: Path | None = None
        self._closed = False

    def request(self, mode: str) -> bool:
        if mode not in ("keep", "discard"):
            raise ValueError("Invalid cancellation mode")
        with self._lock:
            if self._closed or self._mode is not None:
                return False
            if self._path is not None:
                self._write(mode)
            self._mode = mode
            return True

    def _write(self, mode: str) -> None:
        assert self._path is not None
        temp = self._path.with_suffix(".tmp")
        temp.write_text(mode, encoding="ascii")
        temp.replace(self._path)

    def bind(self, path: str | Path) -> None:
        with self._lock:
            self._path = Path(path)
            if self._mode is not None:
                self._write(self._mode)

    def unbind(self) -> None:
        with self._lock:
            self._path = None

    def requested(self) -> bool:
        with self._lock:
            return self._mode is not None

    def finish_build(self) -> bool:
        """Close cancellation window; return False if deployment must be skipped."""
        with self._lock:
            self._closed = True
            return self._mode is None
