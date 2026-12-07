#!/usr/bin/env bash
# ps5-switch-recomp-template — Reproducible PS5 SDK + AppImage Bootstrapper (Linux x86_64)
# SPDX-License-Identifier: GPL-3.0-or-later
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

echo "[1/4] Ensuring PS5 SDK (third_party/ps5-sdk)..."
if [ ! -f "$ROOT_DIR/third_party/ps5-sdk/kit/kit.json" ]; then
    python3 "$ROOT_DIR/scripts/setup_ps5_sdk.py" --download
else
    python3 "$ROOT_DIR/scripts/setup_ps5_sdk.py" --verify-only
fi

echo "[2/4] Checking Python dependencies (PyQt6, Pillow, pytest)..."
PYTHON_BIN="python3"
if ! python3 -c "import PyQt6, PIL, pytest" >/dev/null 2>&1; then
    VENV_DIR="$ROOT_DIR/.venv"
    if [ ! -x "$VENV_DIR/bin/python" ]; then
        python3 -m venv "$VENV_DIR"
    fi
    "$VENV_DIR/bin/pip" install --upgrade pip >/dev/null
    "$VENV_DIR/bin/pip" install -r "$ROOT_DIR/requirements.txt"
    PYTHON_BIN="$VENV_DIR/bin/python"
fi

echo "[3/4] Ensuring appimagetool..."
if ! command -v appimagetool >/dev/null 2>&1 && [ ! -x "$HOME/.local/bin/appimagetool" ]; then
    mkdir -p "$ROOT_DIR/.local/bin"
    if [ ! -x "$ROOT_DIR/.local/bin/appimagetool" ]; then
        curl -fL "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage" \
            -o "$ROOT_DIR/.local/bin/appimagetool"
        chmod +x "$ROOT_DIR/.local/bin/appimagetool"
    fi
    export PATH="$ROOT_DIR/.local/bin:$PATH"
fi

echo "[4/4] Running tests and building AppImage..."
"$PYTHON_BIN" -m pytest -q
"$PYTHON_BIN" "$ROOT_DIR/scripts/make_appimage.py" "$@"
