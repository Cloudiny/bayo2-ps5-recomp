# ps5-switch-recomp-template — Bilingual ES/EN PyQt6 GUI (4-Page PlayStation Builder Architecture).
# SPDX-License-Identifier: GPL-3.0-or-later
"""Parameterized desktop GUI (PS5PortBuilderWindow) with 4-page PlayStation nav, Mods, and WSL2 routing."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from builder import (
    APP_NAME,
    APP_TITLE,
    DATA_SLUG,
    DEFAULT_FPS_CAP,
    DEFAULT_HUD_POS,
    DEFAULT_PS_PROMPTS_MOD,
    DEFAULT_RES,
    GAMEBANANA_GAME_ID,
    GITHUB_REPO,
    GITHUB_URL,
    INI_NAME,
    PORT_SLUG,
    PROJECT_ROOT,
    SUPPORTS_FRAMEGEN,
    TITLE_ID,
    __version__,
)
from builder.artwork import ArtworkOptions
from builder.artwork_task import generate_artwork
from builder.cli import (
    collect_readiness,
    default_cli_prompts_dir,
    default_shaders_dir,
    default_title_dir,
    format_check_report,
    resolve_upstream_root,
    run_build_pipeline,
)
from builder.ffpkg import build_ffpkg
from builder.ftp_deploy import (
    STORAGE_LABELS,
    delete_remote_mod,
    deploy_ffpkg,
    deploy_full_title,
    discover_ps5_storages,
    list_remote_mods,
    normalize_storage_root,
    prompts_dir_name_for_layout,
    storage_paths,
    upload_mod_folder,
)
from builder.game_source import resolve_game_source
from builder.gamebanana import (
    DEFAULT_GAMEBANANA_GAME_ID,
    GameBananaCategory,
    GameBananaMod,
    GameBananaModDetail,
    GameBananaPage,
    download_and_stage_mod,
    ensure_default_ps_prompts_mod,
    fetch_categories,
    fetch_image_bytes,
    fetch_mod_detail,
    fetch_mods,
    fetch_mods_page,
    stage_unpacked_mod_tree,
)

if os.name == "nt":
    from builder import wsl_backend
else:
    wsl_backend = None  # type: ignore[assignment]

# Decrypted-only extensions allowed in the Builder GUI (no .xci/.nsp, no prod.keys)
DECRYPTED_FILE_FILTER = "Decrypted Game (*.nup *.nx *.zip *.7z *.tar *.tar.gz *.tgz *.tar.xz)"
FORBIDDEN_ENCRYPTED_EXTS = (".xci", ".nsp", ".nsz", ".xcz", ".nca", ".keys")
FORBIDDEN_KEY_FILENAMES = ("prod.keys", "title.keys")
ASSETS_DIR = PROJECT_ROOT / "builder" / "assets"

# Bayonetta 2 (PPSA99205) Sapphire Blue, Moonlit Gold & Silver palette
THEME_QSS = """
QMainWindow, QDialog, QWidget#MainSurface {
    background-color: #050e22;
    color: #eef5ff;
    font-family: "Noto Sans", "Inter", "Segoe UI", "DejaVu Sans", sans-serif;
    font-size: 13px;
}
QWidget#Sidebar {
    background-color: #030916;
    border-right: 1px solid #1a3a70;
}
QFrame#BrandHeader { background: transparent; }
QLabel#BrandTitle {
    color: #eef5ff;
    font-family: "Cinzel", "Georgia", "DejaVu Serif", serif;
    font-size: 17px;
    font-weight: 800;
    letter-spacing: 1.1px;
}
QLabel#BrandSub {
    color: #f5c542;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.7px;
}
QFrame#LangPill {
    background-color: #09162b;
    border: 1px solid #1e3f73;
    border-radius: 8px;
}
QPushButton#LangBtn {
    background: transparent;
    color: #9ab4d6;
    border: none;
    border-radius: 6px;
    padding: 6px 10px;
    font-weight: 700;
    font-size: 12px;
}
QPushButton#LangBtn[active="true"] {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #1a75ff, stop:1 #f5c542);
    color: #030916;
}
QPushButton#SubTab {
    background-color: #09162b;
    color: #9ab4d6;
    border: 1px solid #1e3f73;
    border-radius: 8px;
    padding: 6px 14px;
    font-weight: 700;
    font-size: 12px;
}
QPushButton#SubTab:hover {
    border-color: #f5c542;
    color: #eef5ff;
}
QPushButton#SubTab[active="true"] {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #143a75, stop:1 #0a1b38);
    border: 1px solid #f5c542;
    color: #ffe07d;
}
QPushButton#CatTab {
    background-color: #09162b;
    color: #9ab4d6;
    border: 1px solid #1e3f73;
    border-radius: 7px;
    padding: 4px 10px;
    font-weight: 700;
    font-size: 11.5px;
}
QPushButton#CatTab:hover {
    border-color: #4ba8ff;
    color: #eef5ff;
}
QPushButton#CatTab[active="true"] {
    background-color: #143a75;
    border: 1px solid #f5c542;
    color: #ffe07d;
}
QFrame#StatusCard {
    background-color: #09162b;
    border: 1px solid #1e3f73;
    border-radius: 10px;
}
QLabel#Eyebrow {
    color: #f5c542;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 1.1px;
    text-transform: uppercase;
}
QLabel#PageTitle {
    color: #eef5ff;
    font-family: "Cinzel", "Georgia", "DejaVu Serif", serif;
    font-size: 22px;
    font-weight: 800;
}
QLabel#PageDesc {
    color: #9ab4d6;
    font-size: 12px;
}
QFrame#Card {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #0b1d3a, stop:1 #050e22);
    border: 1px solid #1e3f73;
    border-radius: 12px;
}
QFrame#ModalFrame {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #0b1d3a, stop:1 #050e22);
    border: 2px solid #f5c542;
    border-radius: 14px;
}
QLabel#CardTitle {
    color: #e8f1ff;
    font-size: 15px;
    font-weight: 700;
}
QLabel#CardHint {
    color: #9ab4d6;
    font-size: 12px;
}
QLabel#FieldLabel {
    color: #d4e4f7;
    font-size: 12px;
    font-weight: 600;
}
QLineEdit, QComboBox, QSpinBox {
    background-color: #040b16;
    color: #e8f1ff;
    border: 1px solid #224880;
    border-radius: 8px;
    padding: 7px 10px;
    selection-background-color: #2585ff;
    selection-color: #ffffff;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus {
    border: 1px solid #5cc8ff;
}
QComboBox::drop-down { border: none; width: 24px; }
QComboBox::down-arrow {
    image: url(porticons:chevron.png);
    width: 14px;
    height: 14px;
}
QComboBox QAbstractItemView {
    background-color: #09162b;
    color: #e8f1ff;
    border: 1px solid #5cc8ff;
    selection-background-color: #14366b;
    selection-color: #e8f1ff;
}
QCheckBox {
    color: #d4e4f7;
    spacing: 8px;
    font-weight: 500;
}
QCheckBox::indicator {
    width: 17px;
    height: 17px;
    border-radius: 4px;
    border: 1px solid #2c5b9e;
    background-color: #040b16;
}
QCheckBox::indicator:checked {
    background-color: #2585ff;
    border: 1px solid #e8f1ff;
    image: url(porticons:check.png);
}
QPushButton {
    background-color: #0e2242;
    color: #e8f1ff;
    border: 1px solid #244c87;
    border-radius: 8px;
    padding: 8px 14px;
    font-weight: 700;
}
QPushButton:hover {
    background-color: #163666;
    border-color: #5cc8ff;
    color: #ffffff;
}
QPushButton:disabled {
    color: #5a7396;
    background-color: #071122;
    border-color: #142847;
}
QPushButton#PrimaryBtn {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #2585ff, stop:0.55 #1864d4, stop:1 #104699);
    border: 1px solid #5cc8ff;
    color: #ffffff;
    font-weight: 800;
    padding: 9px 18px;
}
QPushButton#PrimaryBtn:hover {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #5cc8ff, stop:0.55 #2585ff, stop:1 #1864d4);
    border: 1px solid #e8f1ff;
}
QProgressBar#BuildProgress {
    background-color: #040b16;
    border: 1px solid #1e3f73;
    border-radius: 8px;
    color: #e8f1ff;
    text-align: center;
    font-weight: 700;
    font-size: 11.5px;
    min-height: 22px;
    max-height: 22px;
}
QProgressBar#BuildProgress::chunk {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #1864d4, stop:0.6 #2585ff, stop:1 #5cc8ff);
    border-radius: 7px;
}
QPlainTextEdit#LogBox {
    background-color: #030812;
    color: #d4e4f7;
    border: 1px solid #1a3663;
    border-radius: 10px;
    font-family: "JetBrains Mono", "Fira Code", "DejaVu Sans Mono", monospace;
    font-size: 11.5px;
    padding: 8px;
}
QPlainTextEdit#TreeBox {
    background-color: #030812;
    color: #e8f1ff;
    border: 1px solid #1e3f73;
    border-radius: 10px;
    font-family: "JetBrains Mono", "Fira Code", "DejaVu Sans Mono", monospace;
    font-size: 11.5px;
    padding: 10px;
}
QFrame#ModCard {
    background-color: #09162b;
    border: 1px solid #1e3f73;
    border-radius: 10px;
}
QFrame#ModCard[selected="true"] {
    background-color: #10264a;
    border: 2px solid #5cc8ff;
}
QListWidget#ModList {
    background-color: #040b16;
    color: #e8f1ff;
    border: 1px solid #1e3f73;
    border-radius: 8px;
    padding: 4px;
}
QPushButton#GithubLink {
    background: transparent;
    border: none;
    color: #7fa1cc;
    font-size: 10.5px;
    font-weight: 600;
    padding: 4px 2px;
    text-align: center;
}
QPushButton#GithubLink:hover {
    color: #e8f1ff;
    text-decoration: underline;
}
QScrollArea, QWidget#qt_scrollarea_viewport, QWidget#ModsGridHost, QWidget#ScrollPage {
    border: none;
    background: transparent;
}
QScrollBar:vertical {
    background: #06101f;
    width: 8px;
    border-radius: 4px;
    margin: 2px;
}
QScrollBar::handle:vertical {
    background: #1e3f73;
    border-radius: 4px;
    min-height: 28px;
}
QScrollBar::handle:vertical:hover {
    background: #2585ff;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
"""

PORT_STYLESHEET = THEME_QSS

UI_STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "window_title": f"{APP_TITLE} — {APP_NAME} ({TITLE_ID} · v{__version__})",
        "brand_title": f"{PORT_SLUG.upper()} PS5",
        "brand_sub": f"{TITLE_ID} · v{__version__}",
        "nav_1_title": "1. Build & Shaders",
        "nav_1_sub": "Decrypted dump & offline shaders",
        "nav_2_title": "2. PS5 Layout & Art",
        "nav_2_sub": "Folder tree & cover / logo art",
        "nav_3_title": "3. Mods (RomFS)",
        "nav_3_sub": "GameBanana & RomFS mods",
        "nav_4_title": "4. Deploy to PS5",
        "nav_4_sub": "Storage picker & save-safe FTP",
        "status_ready": "Ready to build",
        "github_footer": f"GitHub · {GITHUB_REPO}" if GITHUB_REPO else "",
        "btn_connect_sidebar": "Connect to PS5",
        "btn_connected_sidebar": "Connected",
        "btn_reconnect_page": "Reconnect",
        # Modal
        "modal_title": "Connect to your PS5",
        "modal_eyebrow": "PLAYSTATION 5 · FTPSRV",
        "modal_heading": "Connect to your PS5",
        "modal_desc": "Start ftpsrv on your PS5 to detect M.2 NVMe, Internal SSD, or USB storage and deploy directly.",
        "ip_label": "PS5 Local IP",
        "port_label": "FTP Port",
        "storage_detected_label": "Storage detected — choose where to install game and saves:",
        "btn_offline": "Continue Offline",
        "btn_connect_now": "Connect Now",
        "btn_use_storage": "Use selected storage",
        "modal_connecting": "Connecting to PS5 ftpsrv...",
        "modal_connected": "PS5 connected ({n} storage drive(s) detected).",
        "modal_failed": "Connection failed: {err}",
        # Page 1: Build & Shaders
        "p1_eyebrow": "NATIVE RECOMPILATION · PLAYSTATION 5",
        "p1_title": "Build & Offline Shader Pack",
        "p1_desc": f"Builds signed eboot.bin (Zen 2 + RADV Vulkan), DualSense prompts, and offline shader-cache.pack for {APP_TITLE} from your decrypted dump.",
        "card_src_title": "Game Source (Decrypted Only)",
        "card_src_hint": "Pick your extracted exefs + romfs folder OR decrypted .nup / archive (no .xci/.nsp or prod.keys needed).",
        "lbl_game_input": "Decrypted Game (extracted folder / .nup / archive)",
        "ph_game_input": "Select extracted game folder (exefs/ + romfs/) or decrypted archive",
        "btn_browse_file": "Archive...",
        "btn_browse_folder": "Folder...",
        "lbl_output_dir": "Output Bundle Folder (eboot.bin + shader-cache.pack + .ffpkg)",
        "btn_browse": "Browse...",
        "card_preset_title": "PS5 Presets & All-in-One .ffpkg",
        "card_preset_hint": "Recommended: 1440p Standard @ 60 FPS + Top-Right HUD + ShadowMountPlus .ffpkg.",
        "lbl_res": "Resolution",
        "lbl_fps": "FPS Target",
        "lbl_layout": "Controller Layout",
        "lbl_hud_pos": "FPS HUD Position",
        "lbl_framegen": "Frame Generation",
        "chk_pretranslate": "Include offline shader-cache.pack (pre-translated SPIR-V shaders)",
        "chk_ffpkg": f"Package as All-in-One UFS2 .ffpkg for ShadowMountPlus ({TITLE_ID}.ffpkg — Recommended)",
        # Page 2: Layout & Art
        "p2_eyebrow": "VISUAL IDENTITY & FOLDER LAYOUT",
        "p2_title": "PS5 Layout & Cover Art",
        "p2_desc": "Add your own Cover and Logo images — automatically cropped and converted to exact PS5 specs (512x512 icon0.png + 4K BC7 pic0/pic1.dds).",
        "card_art_title": "Custom PS5 Cover & Logo Art (Required)",
        "card_art_hint": "Auto-sized to exact PS5 dimensions (zero bundled/foreign artwork, no manual sliders).",
        "lbl_cover_url": "Cover / Icon URL (optional PNG/JPG)",
        "btn_fetch_url": "Fetch Image",
        "lbl_cover_file": "Local Cover Image (required — PNG/JPG auto-fitted to 4K BC7 pic0/pic1.dds)",
        "lbl_logo_file": "Local Logo Overlay (required — transparent PNG centered on 512x512 icon0.png)",
        "btn_apply_art": "Apply PS5 Artwork",
        "card_tree_title": "Exact PS5 Folder Structure",
        "card_tree_hint": "Target layout for /app0 (.ffpkg) and writable PS5 saves/mods.",
        # Page 3: Mods
        "p3m_eyebrow": (
            f"GAMEBANANA COMMUNITY MODS · GAME ID {DEFAULT_GAMEBANANA_GAME_ID}"
            if DEFAULT_GAMEBANANA_GAME_ID > 0
            else "COMMUNITY & LOCAL ROMFS MODS"
        ),
        "p3m_title": "Mods (GameBanana RomFS)",
        "p3m_desc": "Browse, preview screenshots, stage local RomFS packs into <data_root>/mods/<mod>/romfs/, and upload over FTP. ExeFS/DLL/ReShade mods are blocked.",
        "p3m_disabled_note": f"Remote GameBanana catalog disabled (set 'gamebanana_game_id' > 0 in port_config.json). Use Stage Local Mod... to pack local RomFS archives/folders for {APP_TITLE}.",
        "tab_mods_browse": "Explore GameBanana",
        "tab_mods_local": "Local && PS5 Mods",
        "all_sections": "All",
        "btn_mods_prev": "◀ Prev",
        "btn_mods_next": "Next ▶",
        "page_info_tpl": "Page {page} / {pages} · {total} mods",
        "ph_mod_search": f"Search {APP_TITLE} mods on GameBanana...",
        "btn_mod_search": "Load / Search",
        "btn_mod_gallery": "View All Screenshots",
        "btn_mod_stage": "Stage Local",
        "btn_mod_ftp": "Install to PS5",
        "btn_stage_local_mod": "Stage Local Mod...",
        "lbl_local_mods": "Local Staged Mods (mods/)",
        "lbl_ps5_mods": "Installed on PS5 (FTP)",
        "btn_push_local_mod": "Upload Selected to PS5",
        "btn_refresh_ps5_mods": "Refresh PS5 Mods",
        "btn_delete_ps5_mod": "Remove from PS5",
        "mod_select_hint": "Select any mod card on the left to inspect screenshots, description, and files.",
        # Page 4: Deploy
        "p4_eyebrow": "SAFE DEPLOYMENT · FTPSRV",
        "p4_title": "Deploy to PS5 (FTP)",
        "p4_desc": "Only writes inside {title_root} and {data_root}. Never touches other titles or saves/user_<uid>/.",
        "card_conn_title": "Console Connection & Storage",
        "card_conn_hint": "Start ftpsrv on your PS5, connect, and choose M.2 NVMe (/mnt/ext1 recommended), Internal SSD, or USB.",
        "lbl_storage": "PS5 Storage Target",
        "btn_connect_page": "Connect to PS5",
        "chk_dry_run": "Dry Run (no network)",
        "chk_force": "Force re-upload (ignore SIZE)",
        "deploy_auto_note": (
            f"Safe deploy uploads {TITLE_ID}.ffpkg (when .ffpkg is checked) or the loose PS5 bundle + {INI_NAME} + "
            "shader-cache.pack (skipping unchanged files by SIZE). Per-user saves in saves/user_<uid>/ are strictly protected."
        ),
        # Bottom bar
        "btn_verify": "Verify Kit",
        "btn_ftp_only": "FTP Upload Only",
        "btn_build": "Build PS5",
        "btn_build_deploy": "Build + Deploy to PS5",
        "log_ready": f"[{DATA_SLUG}] {APP_NAME} ready ({TITLE_ID}). Select your decrypted game folder or connect your PS5.",
        "err_no_game": "Select a decrypted game folder (exefs/ + romfs/) or decrypted archive first.",
        "err_decrypted_only": "Encrypted .xci / .nsp files and prod.keys are not accepted. Provide a decrypted extracted folder (exefs/ + romfs/) or decrypted archive.",
        "err_no_ip": "Enter your PS5 Local IP first (or enable Dry Run).",
        "err_no_art": "Select a cover image (or fetch one from URL) first.",
        "err_need_cover_logo": "Both Cover and Logo images are required before building. Select both in tab '2. PS5 Layout & Art'.",
    },
    "es": {
        "window_title": f"{APP_TITLE} — {APP_NAME} ({TITLE_ID} · v{__version__})",
        "brand_title": f"{PORT_SLUG.upper()} PS5",
        "brand_sub": f"{TITLE_ID} · v{__version__}",
        "nav_1_title": "1. Build y Shaders",
        "nav_1_sub": "Carpeta desencriptada y shaders",
        "nav_2_title": "2. Layout y Arte PS5",
        "nav_2_sub": "Estructura y portada / logo",
        "nav_3_title": "3. Mods (RomFS)",
        "nav_3_sub": "GameBanana y mods RomFS",
        "nav_4_title": "4. Deploy a PS5",
        "nav_4_sub": "Selector de disco y FTP seguro",
        "status_ready": "Listo para compilar",
        "github_footer": f"GitHub · {GITHUB_REPO}" if GITHUB_REPO else "",
        "btn_connect_sidebar": "Conectar a PS5",
        "btn_connected_sidebar": "Conectado",
        "btn_reconnect_page": "Reconectar",
        # Modal
        "modal_title": "Conectar a tu PS5",
        "modal_eyebrow": "PLAYSTATION 5 · FTPSRV",
        "modal_heading": "Conectar a tu PS5",
        "modal_desc": "Inicia ftpsrv en tu PS5 para detectar M.2 NVMe, SSD Interno o USB e instalar directamente.",
        "ip_label": "IP Local de PS5",
        "port_label": "Puerto FTP",
        "storage_detected_label": "Almacenamiento detectado — elige dónde instalar juego y partidas:",
        "btn_offline": "Seguir sin conexión",
        "btn_connect_now": "Conectar ahora",
        "btn_use_storage": "Usar disco seleccionado",
        "modal_connecting": "Conectando con ftpsrv en PS5...",
        "modal_connected": "PS5 conectado ({n} unidad(es) detectada(s)).",
        "modal_failed": "Error al conectar: {err}",
        # Page 1: Build & Shaders
        "p1_eyebrow": "RECOMPILACIÓN NATIVA · PLAYSTATION 5",
        "p1_title": "Compilar y Empaquetar Shaders",
        "p1_desc": f"Genera eboot.bin firmado (Zen 2 + RADV Vulkan), prompts DualSense y shader-cache.pack offline para {APP_TITLE} desde tu volcado desencriptado.",
        "card_src_title": "Origen del Juego (Solo Desencriptado)",
        "card_src_hint": "Elige tu carpeta ya extraída (exefs + romfs) O archivo .nup / comprimido desencriptado (sin .xci/.nsp ni prod.keys).",
        "lbl_game_input": "Juego desencriptado (carpeta extraída / .nup / comprimido)",
        "ph_game_input": "Selecciona carpeta del juego (exefs/ + romfs/) o archivo desencriptado",
        "btn_browse_file": "Archivo...",
        "btn_browse_folder": "Carpeta...",
        "lbl_output_dir": "Carpeta de Salida (eboot.bin + shader-cache.pack + .ffpkg)",
        "btn_browse": "Explorar...",
        "card_preset_title": "Ajustes PS5 y .ffpkg Todo-en-Uno",
        "card_preset_hint": "Recomendado: 1440p Estándar a 60 FPS + HUD Arriba Derecha + .ffpkg ShadowMountPlus.",
        "lbl_res": "Resolución",
        "lbl_fps": "Límite de FPS",
        "lbl_layout": "Botones / Control",
        "lbl_hud_pos": "Posición Medidor FPS",
        "lbl_framegen": "Generación de Cuadros",
        "chk_pretranslate": "Incluir shader-cache.pack offline (shaders SPIR-V precompilados)",
        "chk_ffpkg": f"Empaquetar como .ffpkg UFS2 Todo-en-Uno para ShadowMountPlus ({TITLE_ID}.ffpkg — Recomendado)",
        # Page 2: Layout & Art
        "p2_eyebrow": "IDENTIDAD VISUAL Y ESTRUCTURA",
        "p2_title": "Layout PS5 y Arte de Portada",
        "p2_desc": "Agrega tu propia Portada y Logo — se recortan y convierten automáticamente a medidas exactas de PS5 (icon0.png 512x512 + pic0/pic1.dds 4K BC7).",
        "card_art_title": "Arte Personalizado PS5 (Portada y Logo Obligatorios)",
        "card_art_hint": "Ajuste automático a medidas exactas de PS5 (cero arte incluido/ajeno, sin controles manuales).",
        "lbl_cover_url": "URL de Portada / Ícono (PNG/JPG opcional)",
        "btn_fetch_url": "Descargar",
        "lbl_cover_file": "Portada Local (obligatoria — PNG/JPG autoajustada a 4K BC7 pic0/pic1.dds)",
        "lbl_logo_file": "Logo Local (obligatorio — PNG transparente centrado en icon0.png 512x512)",
        "btn_apply_art": "Aplicar Arte PS5",
        "card_tree_title": "Estructura Exacta de Carpetas en PS5",
        "card_tree_hint": "Distribución en /app0 (.ffpkg) y carpetas escribibles de partidas y mods.",
        # Page 3: Mods
        "p3m_eyebrow": (
            f"MODS COMUNITARIOS GAMEBANANA · GAME ID {DEFAULT_GAMEBANANA_GAME_ID}"
            if DEFAULT_GAMEBANANA_GAME_ID > 0
            else "MODS COMUNITARIOS Y ROMFS LOCAL"
        ),
        "p3m_title": "Mods (GameBanana RomFS)",
        "p3m_desc": "Explora, revisa capturas, prepara packs RomFS locales en <data_root>/mods/<mod>/romfs/ y súbelos por FTP. Se bloquean mods ExeFS/DLL/ReShade.",
        "p3m_disabled_note": f"Catálogo remoto de GameBanana desactivado ('gamebanana_game_id' = 0 en port_config.json). Usa Preparar Mod Local... para agregar carpetas RomFS en {APP_TITLE}.",
        "tab_mods_browse": "Explorar GameBanana",
        "tab_mods_local": "Mods Locales && PS5",
        "all_sections": "Todos",
        "btn_mods_prev": "◀ Anterior",
        "btn_mods_next": "Siguiente ▶",
        "page_info_tpl": "Página {page} / {pages} · {total} mods",
        "ph_mod_search": f"Buscar mods de {APP_TITLE} en GameBanana...",
        "btn_mod_search": "Buscar / Cargar",
        "btn_mod_gallery": "Ver Todas las Capturas",
        "btn_mod_stage": "Preparar Local",
        "btn_mod_ftp": "Instalar en PS5",
        "btn_stage_local_mod": "Preparar Mod Local...",
        "lbl_local_mods": "Mods Locales Preparados (mods/)",
        "lbl_ps5_mods": "Instalados en PS5 (FTP)",
        "btn_push_local_mod": "Subir Seleccionado a PS5",
        "btn_refresh_ps5_mods": "Actualizar Lista PS5",
        "btn_delete_ps5_mod": "Eliminar de PS5",
        "mod_select_hint": "Selecciona un mod a la izquierda para inspeccionar capturas, descripción y archivos.",
        # Page 4: Deploy
        "p4_eyebrow": "DESPLIEGUE SEGURO · FTPSRV",
        "p4_title": "Desplegar en PS5 (FTP)",
        "p4_desc": "Solo escribe dentro de {title_root} y {data_root}. Nunca toca otros títulos ni saves/user_<uid>/.",
        "card_conn_title": "Conexión con Consola y Almacenamiento",
        "card_conn_hint": "Inicia ftpsrv en tu PS5, conecta y elige M.2 NVMe (/mnt/ext1 recomendado), SSD Interno o USB.",
        "lbl_storage": "Disco Destino PS5",
        "btn_connect_page": "Conectar a PS5",
        "chk_dry_run": "Simulación (sin red)",
        "chk_force": "Forzar re-subida (ignorar SIZE)",
        "deploy_auto_note": (
            f"El despliegue seguro sube {TITLE_ID}.ffpkg (si .ffpkg está activo) o el paquete PS5 + {INI_NAME} + "
            "shader-cache.pack (omitiendo archivos iguales por SIZE). Las partidas por usuario en saves/user_<uid>/ están protegidas."
        ),
        # Bottom bar
        "btn_verify": "Verificar Kit",
        "btn_ftp_only": "Solo Subir FTP",
        "btn_build": "Compilar PS5",
        "btn_build_deploy": "Compilar + Subir a PS5",
        "log_ready": f"[{DATA_SLUG}] {APP_NAME} listo ({TITLE_ID}). Elige tu carpeta desencriptada o conecta tu PS5.",
        "err_no_game": "Selecciona primero una carpeta desencriptada (exefs/ + romfs/) o archivo desencriptado.",
        "err_decrypted_only": "No se permiten archivos encriptados (.xci / .nsp) ni prod.keys. Usa una carpeta desencriptada (exefs/ + romfs/) o archivo desencriptado.",
        "err_no_ip": "Ingresa primero la IP local de tu PS5 (o activa Simulación).",
        "err_no_art": "Selecciona primero una imagen de portada (o descárgala desde URL).",
        "err_need_cover_logo": "Se requieren tanto la Portada como el Logo antes de compilar. Selecciónalos en '2. Layout y Arte PS5'.",
    },
}


def validate_decrypted_input(path_text: str) -> str | None:
    """Return error key ('err_no_game' or 'err_decrypted_only') if invalid, else None."""
    txt = path_text.strip()
    if not txt:
        return "err_no_game"
    p = Path(txt).expanduser()
    if p.suffix.lower() in FORBIDDEN_ENCRYPTED_EXTS or p.name.lower() in FORBIDDEN_KEY_FILENAMES:
        return "err_decrypted_only"
    if not p.exists():
        return "err_no_game"
    return None


def _prefs_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".config")
    return base / APP_NAME / "prefs.json"


def _load_saved_lang(default: str = "en") -> str:
    try:
        data = json.loads(_prefs_path().read_text(encoding="utf-8"))
        val = str(data.get("lang", "")).strip().lower()
        if val in UI_STRINGS:
            return val
    except Exception:
        pass
    return default


def _save_lang(lang: str) -> None:
    if lang not in UI_STRINGS:
        return
    try:
        p = _prefs_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = {}
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        data["lang"] = lang
        p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass


def _build_qt_classes() -> Any:
    from PyQt6.QtCore import QDir, QPointF, QRectF, QSize, Qt, QThread, QUrl, pyqtSignal  # noqa: PLC0415
    from PyQt6.QtGui import (  # noqa: PLC0415
        QColor,
        QDesktopServices,
        QIcon,
        QLinearGradient,
        QPainter,
        QPainterPath,
        QPen,
        QPixmap,
    )
    from PyQt6.QtWidgets import (  # noqa: PLC0415
        QCheckBox,
        QComboBox,
        QDialog,
        QFileDialog,
        QFrame,
        QGridLayout,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QListWidget,
        QListWidgetItem,
        QMainWindow,
        QMessageBox,
        QPlainTextEdit,
        QProgressBar,
        QPushButton,
        QScrollArea,
        QSizePolicy,
        QSpinBox,
        QStackedWidget,
        QVBoxLayout,
        QWidget,
    )

    if ASSETS_DIR.is_dir():
        QDir.addSearchPath("porticons", str(ASSETS_DIR))

    class PortCrestLogo(QWidget):
        """Bayonetta 2 twin-crescent Sapphire Blue & Moonlit Silver sidebar seal."""

        def __init__(self, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self.setFixedSize(46, 46)

        def paintEvent(self, event: Any) -> None:  # noqa: N802
            del event
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(QPen(QColor("#e8f1ff"), 2.0))
            painter.setBrush(QColor("#09162b"))
            painter.drawEllipse(QRectF(4, 4, 38, 38))
            painter.setPen(QPen(QColor("#5cc8ff"), 1.2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QRectF(9, 9, 28, 28))
            grad = QLinearGradient(QPointF(15, 11), QPointF(31, 35))
            grad.setColorAt(0.0, QColor("#5cc8ff"))
            grad.setColorAt(1.0, QColor("#2585ff"))
            diamond = QPainterPath()
            for idx, (px, py) in enumerate(((23, 11), (33, 23), (23, 35), (13, 23))):
                if idx == 0:
                    diamond.moveTo(px, py)
                else:
                    diamond.lineTo(px, py)
            diamond.closeSubpath()
            painter.setPen(QPen(QColor("#e8f1ff"), 1.6))
            painter.setBrush(grad)
            painter.drawPath(diamond)
            painter.end()

    def make_ps_icon(shape: str, size: int = 18) -> QIcon:
        px = QPixmap(size, size)
        px.fill(Qt.GlobalColor.transparent)
        painter = QPainter(px)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(QColor(92, 200, 255, 95), 1.0))
        painter.setBrush(QColor("#06101f"))
        painter.drawEllipse(QRectF(1.0, 1.0, size - 2.0, size - 2.0))
        c = size / 2.0
        r = size * 0.26
        if shape == "triangle":
            painter.setPen(QPen(QColor("#5cc8ff"), 1.9))
            tri = QPainterPath()
            tri.moveTo(c, c - r * 1.1)
            tri.lineTo(c + r * 1.05, c + r * 0.85)
            tri.lineTo(c - r * 1.05, c + r * 0.85)
            tri.closeSubpath()
            painter.drawPath(tri)
        elif shape == "square":
            painter.setPen(QPen(QColor("#e882b8"), 1.9))
            painter.drawRoundedRect(QRectF(c - r, c - r, r * 2.0, r * 2.0), 1.4, 1.4)
        elif shape == "circle":
            painter.setPen(QPen(QColor("#f66c60"), 1.9))
            painter.drawEllipse(QRectF(c - r, c - r, r * 2.0, r * 2.0))
        elif shape == "cross":
            painter.setPen(QPen(QColor("#2585ff"), 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawLine(QPointF(c - r, c - r), QPointF(c + r, c + r))
            painter.drawLine(QPointF(c + r, c - r), QPointF(c - r, c + r))
        painter.end()
        return QIcon(px)

    class PSSymbolWidget(QWidget):
        """Crisp fixed-size vector PlayStation button icon (zero clipping)."""

        def __init__(self, shape: str, color: str, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self._shape = shape
            self._color = QColor(color)
            self.setFixedSize(22, 22)

        def set_color(self, color: str) -> None:
            self._color = QColor(color)
            self.update()

        def paintEvent(self, _ev: Any) -> None:  # noqa: N802
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            pen = QPen(self._color, 2.1)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            if self._shape == "triangle":
                path = QPainterPath()
                path.moveTo(11, 3.8)
                path.lineTo(18.5, 17.8)
                path.lineTo(3.5, 17.8)
                path.closeSubpath()
                p.drawPath(path)
            elif self._shape == "circle":
                p.drawEllipse(QRectF(4.2, 4.2, 13.6, 13.6))
            elif self._shape == "cross":
                p.drawLine(QPointF(5.0, 5.0), QPointF(17.0, 17.0))
                p.drawLine(QPointF(17.0, 5.0), QPointF(5.0, 17.0))
            elif self._shape == "square":
                p.drawRect(QRectF(4.5, 4.5, 13.0, 13.0))
            p.end()

    class SidebarNavItem(QFrame):
        """Left-aligned sidebar navigation item with accent bar, PS icon, title, and subtitle."""

        clicked = pyqtSignal()

        def __init__(self, shape: str, accent: str, title: str = "", sub: str = "", parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self._accent = accent
            self._active = False
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setObjectName("NavItem")
            self.setFixedHeight(56)

            lay = QHBoxLayout(self)
            lay.setContentsMargins(0, 0, 10, 0)
            lay.setSpacing(8)

            self._bar = QFrame()
            self._bar.setFixedWidth(3)
            lay.addWidget(self._bar)

            inner = QHBoxLayout()
            inner.setContentsMargins(8, 8, 2, 8)
            inner.setSpacing(10)
            self._sym = PSSymbolWidget(shape, "#5a7396")
            inner.addWidget(self._sym)

            col = QVBoxLayout()
            col.setSpacing(1)
            self._title = QLabel(title)
            self._sub = QLabel(sub)
            col.addWidget(self._title)
            col.addWidget(self._sub)
            inner.addLayout(col, 1)
            lay.addLayout(inner, 1)
            self.set_active(False)

        def set_texts(self, title: str, sub: str) -> None:
            self._title.setText(title)
            self._sub.setText(sub)

        def set_active(self, active: bool) -> None:
            self._active = active
            if active:
                bg = "qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #14366b, stop:1 #0b1c36)"
                border = "1px solid #5cc8ff"
                tcol = "#e8f1ff"
                scol = "#b4c6e0"
            else:
                bg = "transparent"
                border = "1px solid transparent"
                tcol = "#c9dbf2"
                scol = "#7fa1cc"
            self.setStyleSheet(f"QFrame#NavItem {{ background: {bg}; border: {border}; border-radius: 10px; }}")
            self._bar.setStyleSheet(f"background-color: {self._accent if active else 'transparent'}; border-radius: 2px;")
            self._sym.set_color(self._accent if active else "#5a7396")
            self._title.setStyleSheet(f"font-size: 13px; font-weight: 700; color: {tcol}; background: transparent; border: none;")
            self._sub.setStyleSheet(f"font-size: 11px; color: {scol}; background: transparent; border: none;")

        def enterEvent(self, ev: Any) -> None:  # noqa: N802
            if not self._active:
                self.setStyleSheet("QFrame#NavItem { background-color: #0b1c36; border: 1px solid #224880; border-radius: 10px; }")
            super().enterEvent(ev)

        def leaveEvent(self, ev: Any) -> None:  # noqa: N802
            if not self._active:
                self.setStyleSheet("QFrame#NavItem { background: transparent; border: 1px solid transparent; border-radius: 10px; }")
            super().leaveEvent(ev)

        def mouseReleaseEvent(self, ev: Any) -> None:  # noqa: N802
            if ev.button() == Qt.MouseButton.LeftButton:
                self.clicked.emit()
            super().mouseReleaseEvent(ev)

    class AspectThumbWidget(QWidget):
        """Fixed-height image canvas that renders pixmaps with KeepAspectRatio (no distortion/clipping)."""

        def __init__(
            self,
            *,
            height: int = 136,
            bg_color: str = "#040b16",
            border_color: str = "transparent",
            fg_color: str = "#9ab4d6",
            radius: int = 8,
            parent: QWidget | None = None,
        ) -> None:
            super().__init__(parent)
            self._height = int(height)
            self._bg = QColor(bg_color)
            self._border = QColor(border_color) if border_color != "transparent" else None
            self._fg = QColor(fg_color)
            self._radius = radius
            self._pm = QPixmap()
            self._placeholder = "..."
            self.setFixedHeight(self._height)
            self.setMinimumWidth(0)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        def sizeHint(self) -> QSize:  # noqa: N802
            return QSize(160, self._height)

        def minimumSizeHint(self) -> QSize:  # noqa: N802
            return QSize(0, self._height)

        def set_pixmap(self, pm: QPixmap) -> None:
            self._pm = pm
            self._placeholder = ""
            self.update()

        def set_placeholder(self, text: str) -> None:
            self._pm = QPixmap()
            self._placeholder = text
            self.update()

        def paintEvent(self, _ev: Any) -> None:  # noqa: N802
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            rect = QRectF(0.5, 0.5, max(1.0, self.width() - 1.0), max(1.0, self.height() - 1.0))
            path = QPainterPath()
            path.addRoundedRect(rect, self._radius, self._radius)
            p.fillPath(path, self._bg)
            if self._border is not None:
                p.setPen(QPen(self._border, 1.0))
                p.drawPath(path)
            if not self._pm.isNull():
                avail_w = max(8, self.width() - 6)
                avail_h = max(8, self.height() - 6)
                scaled = self._pm.scaled(
                    avail_w,
                    avail_h,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                dx = (self.width() - scaled.width()) // 2
                dy = (self.height() - scaled.height()) // 2
                p.save()
                p.setClipPath(path)
                p.drawPixmap(dx, dy, scaled)
                p.restore()
            elif self._placeholder:
                p.setPen(self._fg)
                p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._placeholder)
            p.end()

    class ClickableModCard(QFrame):
        """Mod card that prevents child size hints from expanding grid column width."""

        clicked = pyqtSignal()

        def __init__(self, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self.setObjectName("ModCard")
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setMinimumWidth(0)
            self.setMinimumHeight(252)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        def minimumSizeHint(self) -> QSize:  # noqa: N802
            sz = super().minimumSizeHint()
            return QSize(0, max(252, sz.height()))

        def sizeHint(self) -> QSize:  # noqa: N802
            sz = super().sizeHint()
            return QSize(220, max(252, sz.height()))

        def mouseReleaseEvent(self, ev: Any) -> None:  # noqa: N802
            if ev.button() == Qt.MouseButton.LeftButton:
                self.clicked.emit()
            super().mouseReleaseEvent(ev)

    class TaskWorker(QThread):
        progress = pyqtSignal(int, str)
        finished_ok = pyqtSignal(object)
        failed = pyqtSignal(str)

        def __init__(self, fn: Callable[[Callable[[int, str], None]], Any]) -> None:
            super().__init__()
            self._fn = fn

        def emit_progress(self, pct: int, msg: str) -> None:
            self.progress.emit(pct, msg)

        def run(self) -> None:
            try:
                res = self._fn(self.emit_progress)
                self.finished_ok.emit(res)
            except Exception as exc:  # noqa: BLE001
                self.failed.emit(str(exc))

    class ImageGalleryDialog(QDialog):
        """Multi-image lightbox carousel for GameBanana mod screenshots."""

        def __init__(self, parent: QWidget | None, *, title: str, urls: list[str]) -> None:
            super().__init__(parent)
            self._urls = urls or []
            self._idx = 0
            self._pix_cache: dict[int, QPixmap] = {}
            self._worker: TaskWorker | None = None

            self.setWindowTitle(title)
            self.setStyleSheet(THEME_QSS)
            self.resize(860, 580)

            lay = QVBoxLayout(self)
            lay.setContentsMargins(16, 16, 16, 16)
            lay.setSpacing(10)

            self.img_label = QLabel()
            self.img_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.img_label.setMinimumHeight(440)
            self.img_label.setStyleSheet("background: #030812; border: 1px solid #1e3f73; border-radius: 10px;")
            lay.addWidget(self.img_label, 1)

            nav = QHBoxLayout()
            self.btn_prev = QPushButton("< Prev")
            self.lbl_counter = QLabel("0 / 0")
            self.lbl_counter.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.btn_next = QPushButton("Next >")
            self.btn_prev.clicked.connect(lambda: self._step(-1))
            self.btn_next.clicked.connect(lambda: self._step(1))
            nav.addWidget(self.btn_prev)
            nav.addStretch(1)
            nav.addWidget(self.lbl_counter)
            nav.addStretch(1)
            nav.addWidget(self.btn_next)
            lay.addLayout(nav)

            self._show_current()

        def _step(self, delta: int) -> None:
            if not self._urls:
                return
            self._idx = (self._idx + delta) % len(self._urls)
            self._show_current()

        def _show_current(self) -> None:
            if not self._urls:
                self.lbl_counter.setText("0 / 0")
                return
            idx = self._idx
            self.lbl_counter.setText(f"{idx + 1} / {len(self._urls)}")
            if idx in self._pix_cache:
                scaled = self._pix_cache[idx].scaled(
                    self.img_label.size(),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                self.img_label.setPixmap(scaled)
                return
            self.img_label.setText("Loading screenshot...")
            url = self._urls[idx]

            def _load(_emit: Callable[[int, str], None]) -> tuple[int, bytes]:
                return idx, fetch_image_bytes(url)

            self._worker = TaskWorker(_load)
            self._worker.finished_ok.connect(self._on_loaded)
            self._worker.failed.connect(lambda err: self.img_label.setText(f"Failed loading image: {err}"))
            self._worker.start()

        def _on_loaded(self, payload: tuple[int, bytes]) -> None:
            idx, raw = payload
            px = QPixmap()
            if px.loadFromData(raw):
                self._pix_cache[idx] = px
                if idx == self._idx:
                    self._show_current()

    class PS5ConnectDialog(QDialog):
        """Startup PS5 ftpsrv connection & storage-detection modal."""

        def __init__(self, parent: QWidget | None, *, lang: str, host: str, port: int) -> None:
            super().__init__(parent)
            self._lang = lang
            self._worker: TaskWorker | None = None
            self.selected_host = host
            self.selected_port = port
            self.selected_storage = "/mnt/ext1"
            self.detected_drives: list[str] = []
            self.connected = False

            t = UI_STRINGS[lang]
            self.setWindowTitle(t["modal_title"])
            self.setStyleSheet(THEME_QSS)
            self.setModal(True)
            self.setMinimumWidth(520)

            outer = QVBoxLayout(self)
            outer.setContentsMargins(14, 14, 14, 14)
            frame = QFrame()
            frame.setObjectName("ModalFrame")
            lay = QVBoxLayout(frame)
            lay.setContentsMargins(22, 20, 22, 20)
            lay.setSpacing(12)

            ey = QLabel(t["modal_eyebrow"])
            ey.setObjectName("Eyebrow")
            hd = QLabel(t["modal_heading"])
            hd.setObjectName("PageTitle")
            ds = QLabel(t["modal_desc"])
            ds.setObjectName("PageDesc")
            ds.setWordWrap(True)
            lay.addWidget(ey)
            lay.addWidget(hd)
            lay.addWidget(ds)

            grid = QGridLayout()
            grid.setHorizontalSpacing(12)
            grid.setVerticalSpacing(6)
            lbl_ip = QLabel(t["ip_label"])
            lbl_ip.setObjectName("FieldLabel")
            self.ip_edit = QLineEdit(host)
            self.ip_edit.setPlaceholderText("192.168.1.50")
            self.ip_edit.setMinimumHeight(36)
            lbl_pt = QLabel(t["port_label"])
            lbl_pt.setObjectName("FieldLabel")
            self.port_spin = QSpinBox()
            self.port_spin.setRange(1, 65535)
            self.port_spin.setValue(port)
            self.port_spin.setMinimumHeight(36)
            self.port_spin.setMinimumWidth(110)
            grid.addWidget(lbl_ip, 0, 0)
            grid.addWidget(lbl_pt, 0, 1)
            grid.addWidget(self.ip_edit, 1, 0)
            grid.addWidget(self.port_spin, 1, 1)
            grid.setColumnStretch(0, 3)
            grid.setColumnStretch(1, 1)
            lay.addLayout(grid)

            self.lbl_status = QLabel("")
            self.lbl_status.setObjectName("CardHint")
            self.lbl_status.setWordWrap(True)
            lay.addWidget(self.lbl_status)

            self.lbl_storage = QLabel(t["storage_detected_label"])
            self.lbl_storage.setObjectName("FieldLabel")
            self.lbl_storage.hide()
            self.cmb_storage = QComboBox()
            self.cmb_storage.setMinimumHeight(36)
            self.cmb_storage.hide()
            lay.addWidget(self.lbl_storage)
            lay.addWidget(self.cmb_storage)

            btn_row = QHBoxLayout()
            self.btn_offline = QPushButton(t["btn_offline"])
            self.btn_primary = QPushButton(t["btn_connect_now"])
            self.btn_primary.setObjectName("PrimaryBtn")
            self.btn_offline.clicked.connect(self.reject)
            self.btn_primary.clicked.connect(self._on_primary_click)
            btn_row.addWidget(self.btn_offline)
            btn_row.addStretch(1)
            btn_row.addWidget(self.btn_primary)
            lay.addLayout(btn_row)
            outer.addWidget(frame)

        def _on_primary_click(self) -> None:
            t = UI_STRINGS[self._lang]
            if self.connected and self.cmb_storage.count() > 0:
                self.selected_storage = str(self.cmb_storage.currentData() or "/mnt/ext1")
                self.selected_host = self.ip_edit.text().strip()
                self.selected_port = int(self.port_spin.value())
                self.accept()
                return
            host = self.ip_edit.text().strip()
            if not host:
                self.lbl_status.setText(t["err_no_ip"])
                return
            port = int(self.port_spin.value())
            self.btn_primary.setEnabled(False)
            self.lbl_status.setText(t["modal_connecting"])

            def _probe(_emit: Callable[[int, str], None]) -> list[str]:
                found = discover_ps5_storages(host, port)
                return [item[0] if isinstance(item, tuple) else str(item) for item in found]

            self._worker = TaskWorker(_probe)
            self._worker.finished_ok.connect(self._on_connected)
            self._worker.failed.connect(self._on_failed)
            self._worker.start()

        def _on_connected(self, roots: list[str]) -> None:
            t = UI_STRINGS[self._lang]
            self.btn_primary.setEnabled(True)
            self.connected = True
            self.detected_drives = roots or ["/mnt/ext1", "/data"]
            self.cmb_storage.clear()
            for root in self.detected_drives:
                lbl_es, lbl_en = STORAGE_LABELS.get(root, (root, root))
                self.cmb_storage.addItem(lbl_es if self._lang == "es" else lbl_en, root)
            self.lbl_status.setText(t["modal_connected"].format(n=len(self.detected_drives)))
            self.lbl_storage.show()
            self.cmb_storage.show()
            self.btn_primary.setText(t["btn_use_storage"])

        def _on_failed(self, err: str) -> None:
            t = UI_STRINGS[self._lang]
            self.btn_primary.setEnabled(True)
            self.lbl_status.setText(t["modal_failed"].format(err=err))

    class PS5PortBuilderWindow(QMainWindow):
        """4-Page PlayStation PS5 Builder GUI (Decrypted Only)."""

        def __init__(self, *, lang: str | None = None, show_connect_modal: bool = True) -> None:
            super().__init__()
            resolved_lang = lang if (lang in UI_STRINGS) else _load_saved_lang("en")
            self._lang = resolved_lang
            self._worker: TaskWorker | None = None
            self._mod_thumb_workers: list[TaskWorker] = []
            self._mods_catalog: list[GameBananaMod] = []
            self._mods_categories: list[GameBananaCategory] = []
            self._active_category_id: int = 0
            self._active_model_name: str = "Mod"
            self._mods_page: int = 1
            self._mods_per_page: int = 30
            self._mods_total_count: int = 0
            self._mods_is_complete: bool = True
            self._mods_render_gen: int = 0
            self._selected_mod_id: int = 0
            self._selected_mod_key: tuple[str, int] = ("Mod", 0)
            self._selected_mod_detail: GameBananaModDetail | None = None
            self._mod_cards: dict[tuple[str, int], QFrame] = {}
            self._mod_thumb_labels: dict[tuple[str, int], Any] = {}
            self._cat_buttons: dict[tuple[str, int], QPushButton] = {}
            self._ps5_connected = False
            self._storage_root = "/mnt/ext1"
            self._nav_buttons: list[SidebarNavItem] = []
            self._mods_loaded_once = False

            self.setStyleSheet(THEME_QSS)
            icon_file = ASSETS_DIR / "builder-icon.png"
            if icon_file.is_file():
                self.setWindowIcon(QIcon(str(icon_file)))
            self.resize(1220, 800)
            self.setMinimumSize(1040, 680)
            self._build_ui()
            self._apply_lang()
            self._select_page(0)
            self._select_mods_subtab(0)
            self._refresh_tree()
            self._refresh_local_mods()
            self._log(UI_STRINGS[self._lang]["log_ready"])

            if show_connect_modal:
                from PyQt6.QtCore import QTimer  # noqa: PLC0415

                QTimer.singleShot(150, self._open_connect_modal)

        def _build_ui(self) -> None:
            central = QWidget()
            central.setObjectName("MainSurface")
            self.setCentralWidget(central)
            root_lay = QHBoxLayout(central)
            root_lay.setContentsMargins(0, 0, 0, 0)
            root_lay.setSpacing(0)

            # ---- Left Sidebar ----
            sidebar = QWidget()
            sidebar.setObjectName("Sidebar")
            sidebar.setFixedWidth(274)
            sb_lay = QVBoxLayout(sidebar)
            sb_lay.setContentsMargins(14, 16, 14, 12)
            sb_lay.setSpacing(10)

            brand = QFrame()
            brand.setObjectName("BrandHeader")
            b_lay = QHBoxLayout(brand)
            b_lay.setContentsMargins(2, 2, 2, 2)
            b_lay.setSpacing(10)
            b_lay.addWidget(PortCrestLogo())
            bt_col = QVBoxLayout()
            bt_col.setSpacing(1)
            self.lbl_brand_title = QLabel()
            self.lbl_brand_title.setObjectName("BrandTitle")
            self.lbl_brand_sub = QLabel()
            self.lbl_brand_sub.setObjectName("BrandSub")
            bt_col.addWidget(self.lbl_brand_title)
            bt_col.addWidget(self.lbl_brand_sub)
            b_lay.addLayout(bt_col)
            b_lay.addStretch(1)
            sb_lay.addWidget(brand)

            lang_pill = QFrame()
            lang_pill.setObjectName("LangPill")
            lp_lay = QHBoxLayout(lang_pill)
            lp_lay.setContentsMargins(3, 3, 3, 3)
            lp_lay.setSpacing(3)
            self.btn_lang_es = QPushButton("Español (ES)")
            self.btn_lang_es.setObjectName("LangBtn")
            self.btn_lang_en = QPushButton("English (EN)")
            self.btn_lang_en.setObjectName("LangBtn")
            self.btn_lang_es.clicked.connect(lambda: self._set_lang("es"))
            self.btn_lang_en.clicked.connect(lambda: self._set_lang("en"))
            lp_lay.addWidget(self.btn_lang_es)
            lp_lay.addWidget(self.btn_lang_en)
            sb_lay.addWidget(lang_pill)

            for idx, (shape, accent) in enumerate(
                (
                    ("triangle", "#5cc8ff"),
                    ("square", "#e882b8"),
                    ("circle", "#f66c60"),
                    ("cross", "#2585ff"),
                )
            ):
                item = SidebarNavItem(shape, accent)
                item.clicked.connect(lambda i=idx: self._select_page(i))
                sb_lay.addWidget(item)
                self._nav_buttons.append(item)

            sb_lay.addStretch(1)

            status_card = QFrame()
            status_card.setObjectName("StatusCard")
            sc_lay = QVBoxLayout(status_card)
            sc_lay.setContentsMargins(12, 10, 12, 10)
            sc_lay.setSpacing(6)
            self.lbl_sidebar_status = QLabel()
            self.lbl_sidebar_status.setObjectName("CardHint")
            self.lbl_sidebar_status.setWordWrap(True)
            self.btn_connect_sb = QPushButton()
            self.btn_connect_sb.clicked.connect(self._open_connect_modal)
            sc_lay.addWidget(self.lbl_sidebar_status)
            sc_lay.addWidget(self.btn_connect_sb)
            sb_lay.addWidget(status_card)

            self.btn_github_credit = QPushButton()
            self.btn_github_credit.setObjectName("GithubLink")
            self.btn_github_credit.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_github_credit.clicked.connect(self._open_github_url)
            self.btn_github_credit.setVisible(bool(GITHUB_REPO))
            sb_lay.addWidget(self.btn_github_credit)

            root_lay.addWidget(sidebar)

            # ---- Right Workspace (Pages + Progress + Log + Action Bar) ----
            right = QWidget()
            r_lay = QVBoxLayout(right)
            r_lay.setContentsMargins(18, 16, 18, 14)
            r_lay.setSpacing(10)

            self.stack = QStackedWidget()
            self.stack.addWidget(self._build_page_1())
            self.stack.addWidget(self._build_page_2())
            self.stack.addWidget(self._build_page_3_mods())
            self.stack.addWidget(self._build_page_4_deploy())
            r_lay.addWidget(self.stack, 1)

            self.progress_bar = QProgressBar()
            self.progress_bar.setObjectName("BuildProgress")
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
            self.progress_bar.hide()
            r_lay.addWidget(self.progress_bar)

            self.log_box = QPlainTextEdit()
            self.log_box.setObjectName("LogBox")
            self.log_box.setReadOnly(True)
            self.log_box.setFixedHeight(106)
            r_lay.addWidget(self.log_box)

            act_row = QHBoxLayout()
            act_row.setSpacing(10)
            self.btn_verify = QPushButton()
            self.btn_verify.setIcon(make_ps_icon("square"))
            self.btn_ftp_only = QPushButton()
            self.btn_ftp_only.setIcon(make_ps_icon("circle"))
            self.btn_build = QPushButton()
            self.btn_build.setIcon(make_ps_icon("triangle"))
            self.btn_build_deploy = QPushButton()
            self.btn_build_deploy.setObjectName("PrimaryBtn")
            self.btn_build_deploy.setIcon(make_ps_icon("cross"))

            self.btn_verify.clicked.connect(self._on_verify)
            self.btn_ftp_only.clicked.connect(self._on_deploy_only)
            self.btn_build.clicked.connect(lambda: self._on_build(deploy_after=False))
            self.btn_build_deploy.clicked.connect(lambda: self._on_build(deploy_after=True))

            for b in (self.btn_verify, self.btn_ftp_only, self.btn_build, self.btn_build_deploy):
                b.setIconSize(QSize(18, 18))
            act_row.addWidget(self.btn_verify)
            act_row.addWidget(self.btn_ftp_only)
            act_row.addStretch(1)
            act_row.addWidget(self.btn_build)
            act_row.addWidget(self.btn_build_deploy)
            r_lay.addLayout(act_row)

            root_lay.addWidget(right, 1)

        def _wrap_scroll(self, inner: QWidget) -> QScrollArea:
            inner.setObjectName("ScrollPage")
            sa = QScrollArea()
            sa.setWidgetResizable(True)
            sa.viewport().setStyleSheet("background: transparent;")
            sa.setWidget(inner)
            return sa

        def _build_page_1(self) -> QWidget:
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(0, 0, 4, 0)
            lay.setSpacing(12)

            self.p1_eyebrow = QLabel()
            self.p1_eyebrow.setObjectName("Eyebrow")
            self.p1_title = QLabel()
            self.p1_title.setObjectName("PageTitle")
            self.p1_desc = QLabel()
            self.p1_desc.setObjectName("PageDesc")
            self.p1_desc.setWordWrap(True)
            lay.addWidget(self.p1_eyebrow)
            lay.addWidget(self.p1_title)
            lay.addWidget(self.p1_desc)

            # Card 1: Decrypted Game Source (NO prod.keys, NO .xci/.nsp)
            c1 = QFrame()
            c1.setObjectName("Card")
            c1_lay = QVBoxLayout(c1)
            c1_lay.setContentsMargins(16, 14, 16, 14)
            c1_lay.setSpacing(8)
            self.c1_title = QLabel()
            self.c1_title.setObjectName("CardTitle")
            self.c1_hint = QLabel()
            self.c1_hint.setObjectName("CardHint")
            self.c1_hint.setWordWrap(True)
            self.lbl_game_input = QLabel()
            self.lbl_game_input.setObjectName("FieldLabel")
            row_game = QHBoxLayout()
            self.game_edit = QLineEdit()
            self.btn_browse_folder = QPushButton()
            self.btn_browse_file = QPushButton()
            self.btn_browse_folder.clicked.connect(self._browse_game_folder)
            self.btn_browse_file.clicked.connect(self._browse_game_file)
            row_game.addWidget(self.game_edit, 1)
            row_game.addWidget(self.btn_browse_folder)
            row_game.addWidget(self.btn_browse_file)

            self.lbl_output_dir = QLabel()
            self.lbl_output_dir.setObjectName("FieldLabel")
            row_out = QHBoxLayout()
            self.out_edit = QLineEdit(str(default_title_dir()))
            self.btn_browse_out = QPushButton()
            self.btn_browse_out.clicked.connect(self._browse_out_dir)
            row_out.addWidget(self.out_edit, 1)
            row_out.addWidget(self.btn_browse_out)

            c1_lay.addWidget(self.c1_title)
            c1_lay.addWidget(self.c1_hint)
            c1_lay.addWidget(self.lbl_game_input)
            c1_lay.addLayout(row_game)
            c1_lay.addWidget(self.lbl_output_dir)
            c1_lay.addLayout(row_out)
            lay.addWidget(c1)

            # Card 2: PS5 Presets & All-in-One .ffpkg
            c2 = QFrame()
            c2.setObjectName("Card")
            c2_lay = QVBoxLayout(c2)
            c2_lay.setContentsMargins(16, 14, 16, 14)
            c2_lay.setSpacing(10)
            self.c2_title = QLabel()
            self.c2_title.setObjectName("CardTitle")
            self.c2_hint = QLabel()
            self.c2_hint.setObjectName("CardHint")
            self.c2_hint.setWordWrap(True)

            grid = QGridLayout()
            grid.setSpacing(8)
            self.lbl_res = QLabel()
            self.lbl_res.setObjectName("FieldLabel")
            self.res_combo = QComboBox()
            self.res_combo.addItem("1440p (2560x1440 — Standard)", "2560x1440")
            self.res_combo.addItem("1080p (1920x1080 — Minimum)", "1920x1080")
            self.res_combo.addItem("4K (3840x2160 — Experimental)", "3840x2160")
            res_idx = self.res_combo.findData(DEFAULT_RES)
            if res_idx >= 0:
                self.res_combo.setCurrentIndex(res_idx)

            self.lbl_fps = QLabel()
            self.lbl_fps.setObjectName("FieldLabel")
            self.fps_combo = QComboBox()
            self.fps_combo.addItem("60 FPS (Default)", 60)
            self.fps_combo.addItem("30 FPS (Locked)", 30)
            self.fps_combo.addItem("120 Hz", 120)
            fps_idx = self.fps_combo.findData(DEFAULT_FPS_CAP)
            if fps_idx >= 0:
                self.fps_combo.setCurrentIndex(fps_idx)

            self.lbl_layout = QLabel()
            self.lbl_layout.setObjectName("FieldLabel")
            self.layout_combo = QComboBox()
            self.layout_combo.addItem("PS5 Standard (✕ Confirm / ○ Cancel)", "western")
            self.layout_combo.addItem("Nintendo Layout (○ Confirm / ✕ Cancel)", "nintendo")

            self.lbl_hud_pos = QLabel()
            self.lbl_hud_pos.setObjectName("FieldLabel")
            self.hud_pos_combo = QComboBox()
            for hud_lbl, hud_val in (
                ("Top Right (Default)", "top_right"),
                ("Top Center", "top_center"),
                ("Top Left", "top_left"),
                ("Bottom Left", "bottom_left"),
                ("Bottom Right", "bottom_right"),
                ("Disabled (OFF)", "off"),
            ):
                self.hud_pos_combo.addItem(hud_lbl, hud_val)
            hud_idx = self.hud_pos_combo.findData(DEFAULT_HUD_POS)
            if hud_idx >= 0:
                self.hud_pos_combo.setCurrentIndex(hud_idx)

            self.lbl_framegen = QLabel()
            self.lbl_framegen.setObjectName("FieldLabel")
            self.framegen_combo = QComboBox()
            self.framegen_combo.addItem("Native (Off)", "off")
            self.framegen_combo.addItem("FSR3 FrameGen 2x", "fsr3")

            grid.addWidget(self.lbl_res, 0, 0)
            grid.addWidget(self.lbl_fps, 0, 1)
            grid.addWidget(self.lbl_layout, 0, 2)
            grid.addWidget(self.res_combo, 1, 0)
            grid.addWidget(self.fps_combo, 1, 1)
            grid.addWidget(self.layout_combo, 1, 2)
            grid.addWidget(self.lbl_hud_pos, 2, 0)
            grid.addWidget(self.hud_pos_combo, 3, 0)
            grid.addWidget(self.lbl_framegen, 2, 1)
            grid.addWidget(self.framegen_combo, 3, 1)
            self.lbl_framegen.setVisible(SUPPORTS_FRAMEGEN)
            self.framegen_combo.setVisible(SUPPORTS_FRAMEGEN)

            self.chk_pretranslate = QCheckBox()
            self.chk_pretranslate.setChecked(True)
            self.chk_ffpkg = QCheckBox()
            self.chk_ffpkg.setChecked(True)
            self.chk_ffpkg.toggled.connect(lambda _v: self._refresh_tree())

            c2_lay.addWidget(self.c2_title)
            c2_lay.addWidget(self.c2_hint)
            c2_lay.addLayout(grid)
            c2_lay.addWidget(self.chk_pretranslate)
            c2_lay.addWidget(self.chk_ffpkg)
            lay.addWidget(c2)
            lay.addStretch(1)
            return self._wrap_scroll(page)

        def _build_page_2(self) -> QWidget:
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(0, 0, 4, 0)
            lay.setSpacing(12)

            self.p2_eyebrow = QLabel()
            self.p2_eyebrow.setObjectName("Eyebrow")
            self.p2_title = QLabel()
            self.p2_title.setObjectName("PageTitle")
            self.p2_desc = QLabel()
            self.p2_desc.setObjectName("PageDesc")
            self.p2_desc.setWordWrap(True)
            lay.addWidget(self.p2_eyebrow)
            lay.addWidget(self.p2_title)
            lay.addWidget(self.p2_desc)

            c_art = QFrame()
            c_art.setObjectName("Card")
            a_lay = QVBoxLayout(c_art)
            a_lay.setContentsMargins(16, 14, 16, 14)
            a_lay.setSpacing(8)
            self.c_art_title = QLabel()
            self.c_art_title.setObjectName("CardTitle")
            self.c_art_hint = QLabel()
            self.c_art_hint.setObjectName("CardHint")
            self.c_art_hint.setWordWrap(True)

            self.lbl_cover_url = QLabel()
            self.lbl_cover_url.setObjectName("FieldLabel")
            row_url = QHBoxLayout()
            self.url_edit = QLineEdit()
            self.url_edit.setPlaceholderText("https://.../cover.png")
            self.btn_fetch_url = QPushButton()
            self.btn_fetch_url.clicked.connect(self._on_fetch_art_url)
            row_url.addWidget(self.url_edit, 1)
            row_url.addWidget(self.btn_fetch_url)

            self.lbl_cover_file = QLabel()
            self.lbl_cover_file.setObjectName("FieldLabel")
            row_cov = QHBoxLayout()
            self.cover_edit = QLineEdit()
            self.btn_browse_cover = QPushButton()
            self.btn_browse_cover.clicked.connect(self._browse_cover)
            row_cov.addWidget(self.cover_edit, 1)
            row_cov.addWidget(self.btn_browse_cover)

            self.lbl_logo_file = QLabel()
            self.lbl_logo_file.setObjectName("FieldLabel")
            row_logo = QHBoxLayout()
            self.logo_edit = QLineEdit()
            self.btn_browse_logo = QPushButton()
            self.btn_browse_logo.clicked.connect(self._browse_logo)
            row_logo.addWidget(self.logo_edit, 1)
            row_logo.addWidget(self.btn_browse_logo)

            self.btn_apply_art = QPushButton()
            self.btn_apply_art.clicked.connect(self._on_apply_artwork)

            a_lay.addWidget(self.c_art_title)
            a_lay.addWidget(self.c_art_hint)
            a_lay.addWidget(self.lbl_cover_url)
            a_lay.addLayout(row_url)
            a_lay.addWidget(self.lbl_cover_file)
            a_lay.addLayout(row_cov)
            a_lay.addWidget(self.lbl_logo_file)
            a_lay.addLayout(row_logo)
            a_lay.addWidget(self.btn_apply_art, 0, Qt.AlignmentFlag.AlignLeft)
            lay.addWidget(c_art)

            c_tree = QFrame()
            c_tree.setObjectName("Card")
            t_lay = QVBoxLayout(c_tree)
            t_lay.setContentsMargins(16, 14, 16, 14)
            t_lay.setSpacing(6)
            self.c_tree_title = QLabel()
            self.c_tree_title.setObjectName("CardTitle")
            self.c_tree_hint = QLabel()
            self.c_tree_hint.setObjectName("CardHint")
            self.tree_box = QPlainTextEdit()
            self.tree_box.setObjectName("TreeBox")
            self.tree_box.setReadOnly(True)
            self.tree_box.setMinimumHeight(185)
            t_lay.addWidget(self.c_tree_title)
            t_lay.addWidget(self.c_tree_hint)
            t_lay.addWidget(self.tree_box)
            lay.addWidget(c_tree)
            lay.addStretch(1)
            return self._wrap_scroll(page)

        def _build_page_3_mods(self) -> QWidget:
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(0, 0, 4, 0)
            lay.setSpacing(10)

            self.p3m_eyebrow = QLabel()
            self.p3m_eyebrow.setObjectName("Eyebrow")
            self.p3m_title = QLabel()
            self.p3m_title.setObjectName("PageTitle")
            self.p3m_desc = QLabel()
            self.p3m_desc.setObjectName("PageDesc")
            self.p3m_desc.setWordWrap(True)
            lay.addWidget(self.p3m_eyebrow)
            lay.addWidget(self.p3m_title)
            lay.addWidget(self.p3m_desc)

            self.lbl_gb_disabled = QLabel()
            self.lbl_gb_disabled.setObjectName("CardHint")
            self.lbl_gb_disabled.setWordWrap(True)
            self.lbl_gb_disabled.setVisible(DEFAULT_GAMEBANANA_GAME_ID <= 0)
            lay.addWidget(self.lbl_gb_disabled)

            # Sub-tabs: Explore GameBanana | Local && PS5 Mods
            sub_bar = QHBoxLayout()
            sub_bar.setSpacing(8)
            self.btn_sub_browse = QPushButton()
            self.btn_sub_browse.setObjectName("SubTab")
            self.btn_sub_browse.clicked.connect(lambda: self._select_mods_subtab(0))
            self.btn_sub_local = QPushButton()
            self.btn_sub_local.setObjectName("SubTab")
            self.btn_sub_local.clicked.connect(lambda: self._select_mods_subtab(1))
            self.lbl_mods_count = QLabel("")
            self.lbl_mods_count.setObjectName("CardHint")
            sub_bar.addWidget(self.btn_sub_browse)
            sub_bar.addWidget(self.btn_sub_local)
            sub_bar.addSpacing(8)
            sub_bar.addWidget(self.lbl_mods_count)
            sub_bar.addStretch(1)
            lay.addLayout(sub_bar)

            self.mods_sub_stack = QStackedWidget()
            lay.addWidget(self.mods_sub_stack, 1)

            # ---- Sub-tab 0: Explore GameBanana ----
            browse_w = QWidget()
            b_lay = QVBoxLayout(browse_w)
            b_lay.setContentsMargins(0, 2, 0, 0)
            b_lay.setSpacing(8)

            bar = QHBoxLayout()
            bar.setSpacing(8)
            self.mod_search_edit = QLineEdit()
            self.mod_search_edit.returnPressed.connect(lambda: self._on_search_mods(reset_page=True))
            self.mod_sort_combo = QComboBox()
            self.mod_sort_combo.addItem("Default / Newest", "default")
            self.mod_sort_combo.addItem("Most Downloaded", "most_downloaded")
            self.mod_sort_combo.addItem("Most Liked", "most_liked")
            self.mod_sort_combo.addItem("Updated", "updated")
            self.mod_sort_combo.currentIndexChanged.connect(lambda _idx: self._on_search_mods(reset_page=True) if self._mods_loaded_once else None)
            self.btn_mod_search = QPushButton()
            self.btn_mod_search.setObjectName("PrimaryBtn")
            self.btn_mod_search.clicked.connect(lambda: self._on_search_mods(reset_page=True))
            gb_enabled = DEFAULT_GAMEBANANA_GAME_ID > 0
            self.mod_search_edit.setEnabled(gb_enabled)
            self.mod_sort_combo.setEnabled(gb_enabled)
            self.btn_mod_search.setEnabled(gb_enabled)
            bar.addWidget(self.mod_search_edit, 1)
            bar.addWidget(self.mod_sort_combo)
            bar.addWidget(self.btn_mod_search)
            b_lay.addLayout(bar)

            # GameBanana Sections filter bar (populated dynamically + All)
            self.cat_bar_host = QWidget()
            self.cat_bar_layout = QHBoxLayout(self.cat_bar_host)
            self.cat_bar_layout.setContentsMargins(0, 0, 0, 0)
            self.cat_bar_layout.setSpacing(6)
            b_lay.addWidget(self.cat_bar_host)

            split = QHBoxLayout()
            split.setSpacing(12)

            left_col = QVBoxLayout()
            left_col.setSpacing(6)
            self.mods_grid_scroll = QScrollArea()
            self.mods_grid_scroll.setWidgetResizable(True)
            self.mods_grid_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.mods_grid_scroll.viewport().setStyleSheet("background: transparent;")
            self.mods_grid_host = QWidget()
            self.mods_grid_host.setObjectName("ModsGridHost")
            self.mods_grid_host.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
            self.mods_grid_layout = QGridLayout(self.mods_grid_host)
            self.mods_grid_layout.setSizeConstraint(self.mods_grid_layout.SizeConstraint.SetMinimumSize)
            self.mods_grid_layout.setContentsMargins(2, 2, 6, 2)
            self.mods_grid_layout.setSpacing(8)
            self.mods_grid_layout.setColumnStretch(0, 1)
            self.mods_grid_layout.setColumnStretch(1, 1)
            self.mods_grid_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
            self.mods_grid_scroll.setWidget(self.mods_grid_host)
            left_col.addWidget(self.mods_grid_scroll, 1)

            page_bar = QHBoxLayout()
            page_bar.setSpacing(8)
            self.btn_mods_prev = QPushButton()
            self.btn_mods_prev.setEnabled(False)
            self.btn_mods_prev.clicked.connect(lambda: self._go_mods_page(-1))
            self.lbl_mods_page_info = QLabel("")
            self.lbl_mods_page_info.setObjectName("CardHint")
            self.lbl_mods_page_info.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.btn_mods_next = QPushButton()
            self.btn_mods_next.setEnabled(False)
            self.btn_mods_next.clicked.connect(lambda: self._go_mods_page(1))
            page_bar.addWidget(self.btn_mods_prev)
            page_bar.addStretch(1)
            page_bar.addWidget(self.lbl_mods_page_info)
            page_bar.addStretch(1)
            page_bar.addWidget(self.btn_mods_next)
            left_col.addLayout(page_bar)
            split.addLayout(left_col, 3)

            detail_card = QFrame()
            detail_card.setObjectName("Card")
            detail_card.setMinimumWidth(265)
            detail_card.setMaximumWidth(355)
            d_lay = QVBoxLayout(detail_card)
            d_lay.setContentsMargins(12, 10, 12, 10)
            d_lay.setSpacing(7)

            self.lbl_mod_title = QLabel()
            self.lbl_mod_title.setObjectName("CardTitle")
            self.lbl_mod_title.setWordWrap(True)
            self.lbl_mod_meta = QLabel()
            self.lbl_mod_meta.setObjectName("CardHint")
            self.lbl_mod_meta.setWordWrap(True)

            self.lbl_mod_preview = AspectThumbWidget(
                height=104,
                bg_color="#040b16",
                border_color="#1e3f73",
                fg_color="#9ab4d6",
                radius=8,
            )
            self.lbl_mod_preview.set_placeholder("")

            self.btn_mod_gallery = QPushButton()
            self.btn_mod_gallery.setEnabled(False)
            self.btn_mod_gallery.clicked.connect(self._on_open_mod_gallery)

            self.txt_mod_desc = QPlainTextEdit()
            self.txt_mod_desc.setObjectName("TreeBox")
            self.txt_mod_desc.setReadOnly(True)
            self.txt_mod_desc.setMinimumHeight(48)

            self.mod_files_combo = QComboBox()
            dl_row = QHBoxLayout()
            dl_row.setSpacing(6)
            self.btn_mod_stage = QPushButton()
            self.btn_mod_stage.setEnabled(False)
            self.btn_mod_stage.clicked.connect(lambda: self._on_install_mod(push_ftp=False))
            self.btn_mod_ftp = QPushButton()
            self.btn_mod_ftp.setObjectName("PrimaryBtn")
            self.btn_mod_ftp.setEnabled(False)
            self.btn_mod_ftp.clicked.connect(lambda: self._on_install_mod(push_ftp=True))
            dl_row.addWidget(self.btn_mod_stage, 1)
            dl_row.addWidget(self.btn_mod_ftp, 1)

            d_lay.addWidget(self.lbl_mod_title)
            d_lay.addWidget(self.lbl_mod_meta)
            d_lay.addWidget(self.lbl_mod_preview)
            d_lay.addWidget(self.btn_mod_gallery)
            d_lay.addWidget(self.txt_mod_desc, 1)
            d_lay.addWidget(self.mod_files_combo)
            d_lay.addLayout(dl_row)
            split.addWidget(detail_card, 2)
            b_lay.addLayout(split, 1)
            self.mods_sub_stack.addWidget(browse_w)

            # ---- Sub-tab 1: Local && PS5 Installed Mods ----
            mgr_card = QFrame()
            mgr_card.setObjectName("Card")
            m_lay = QGridLayout(mgr_card)
            m_lay.setContentsMargins(14, 12, 14, 12)
            m_lay.setSpacing(10)

            self.lbl_local_mods = QLabel()
            self.lbl_local_mods.setObjectName("FieldLabel")
            self.lbl_ps5_mods = QLabel()
            self.lbl_ps5_mods.setObjectName("FieldLabel")

            self.list_local_mods = QListWidget()
            self.list_local_mods.setObjectName("ModList")
            self.list_local_mods.setMinimumHeight(200)

            self.list_ps5_mods = QListWidget()
            self.list_ps5_mods.setObjectName("ModList")
            self.list_ps5_mods.setMinimumHeight(200)

            local_btns = QHBoxLayout()
            local_btns.setSpacing(8)
            self.btn_stage_local_mod = QPushButton()
            self.btn_stage_local_mod.clicked.connect(self._on_stage_local_mod)
            self.btn_push_local_mod = QPushButton()
            self.btn_push_local_mod.setObjectName("PrimaryBtn")
            self.btn_push_local_mod.clicked.connect(self._on_push_selected_local_mod)
            local_btns.addWidget(self.btn_stage_local_mod)
            local_btns.addWidget(self.btn_push_local_mod)

            ps5_btns = QHBoxLayout()
            ps5_btns.setSpacing(8)
            self.btn_refresh_ps5_mods = QPushButton()
            self.btn_refresh_ps5_mods.clicked.connect(self._on_refresh_ps5_mods)
            self.btn_delete_ps5_mod = QPushButton()
            self.btn_delete_ps5_mod.clicked.connect(self._on_delete_ps5_mod)
            ps5_btns.addWidget(self.btn_refresh_ps5_mods)
            ps5_btns.addWidget(self.btn_delete_ps5_mod)

            m_lay.addWidget(self.lbl_local_mods, 0, 0)
            m_lay.addWidget(self.lbl_ps5_mods, 0, 1)
            m_lay.addWidget(self.list_local_mods, 1, 0)
            m_lay.addWidget(self.list_ps5_mods, 1, 1)
            m_lay.addLayout(local_btns, 2, 0)
            m_lay.addLayout(ps5_btns, 2, 1)
            self.mods_sub_stack.addWidget(mgr_card)
            return page

        def _build_page_4_deploy(self) -> QWidget:
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(0, 0, 4, 0)
            lay.setSpacing(12)

            self.p4_eyebrow = QLabel()
            self.p4_eyebrow.setObjectName("Eyebrow")
            self.p4_title = QLabel()
            self.p4_title.setObjectName("PageTitle")
            self.p4_desc = QLabel()
            self.p4_desc.setObjectName("PageDesc")
            self.p4_desc.setWordWrap(True)
            lay.addWidget(self.p4_eyebrow)
            lay.addWidget(self.p4_title)
            lay.addWidget(self.p4_desc)

            c_conn = QFrame()
            c_conn.setObjectName("Card")
            c_lay = QVBoxLayout(c_conn)
            c_lay.setContentsMargins(16, 14, 16, 14)
            c_lay.setSpacing(10)
            self.c_conn_title = QLabel()
            self.c_conn_title.setObjectName("CardTitle")
            self.c_conn_hint = QLabel()
            self.c_conn_hint.setObjectName("CardHint")
            self.c_conn_hint.setWordWrap(True)

            grid = QGridLayout()
            grid.setSpacing(8)
            self.lbl_ip_p3 = QLabel()
            self.lbl_ip_p3.setObjectName("FieldLabel")
            self.ip_edit = QLineEdit()
            self.ip_edit.setPlaceholderText("192.168.1.50")
            self.lbl_port_p3 = QLabel()
            self.lbl_port_p3.setObjectName("FieldLabel")
            self.port_spin = QSpinBox()
            self.port_spin.setRange(1, 65535)
            self.port_spin.setValue(2121)
            self.lbl_storage_p3 = QLabel()
            self.lbl_storage_p3.setObjectName("FieldLabel")
            self.storage_combo = QComboBox()
            for root in ("/mnt/ext1", "/data", "/mnt/ext0", "/mnt/usb0"):
                lbl_es, lbl_en = STORAGE_LABELS.get(root, (root, root))
                self.storage_combo.addItem(lbl_es if self._lang == "es" else lbl_en, root)
            self.storage_combo.currentIndexChanged.connect(self._on_storage_changed)
            self.btn_connect_p3 = QPushButton()
            self.btn_connect_p3.clicked.connect(self._open_connect_modal)

            grid.addWidget(self.lbl_ip_p3, 0, 0)
            grid.addWidget(self.lbl_port_p3, 0, 1)
            grid.addWidget(self.ip_edit, 1, 0)
            grid.addWidget(self.port_spin, 1, 1)
            grid.addWidget(self.lbl_storage_p3, 2, 0)
            grid.addWidget(self.storage_combo, 3, 0)
            grid.addWidget(self.btn_connect_p3, 3, 1)
            grid.setColumnStretch(0, 3)
            grid.setColumnStretch(1, 1)

            opt_row = QHBoxLayout()
            self.chk_dry_run = QCheckBox()
            self.chk_force = QCheckBox()
            opt_row.addWidget(self.chk_dry_run)
            opt_row.addWidget(self.chk_force)
            opt_row.addStretch(1)

            self.lbl_deploy_note = QLabel()
            self.lbl_deploy_note.setObjectName("CardHint")
            self.lbl_deploy_note.setWordWrap(True)

            c_lay.addWidget(self.c_conn_title)
            c_lay.addWidget(self.c_conn_hint)
            c_lay.addLayout(grid)
            c_lay.addLayout(opt_row)
            c_lay.addWidget(self.lbl_deploy_note)
            lay.addWidget(c_conn)
            lay.addStretch(1)
            return self._wrap_scroll(page)

        def _set_lang(self, lang: str) -> None:
            if lang not in UI_STRINGS:
                return
            self._lang = lang
            _save_lang(lang)
            self._apply_lang()
            self._refresh_tree()

        def _apply_lang(self) -> None:
            t = UI_STRINGS[self._lang]
            self.setWindowTitle(t["window_title"])
            self.lbl_brand_title.setText(t["brand_title"])
            self.lbl_brand_sub.setText(t["brand_sub"])

            for btn, active in ((self.btn_lang_es, self._lang == "es"), (self.btn_lang_en, self._lang == "en")):
                btn.setProperty("active", "true" if active else "false")
                btn.style().unpolish(btn)
                btn.style().polish(btn)

            nav_pairs = (
                (t["nav_1_title"], t["nav_1_sub"]),
                (t["nav_2_title"], t["nav_2_sub"]),
                (t["nav_3_title"], t["nav_3_sub"]),
                (t["nav_4_title"], t["nav_4_sub"]),
            )
            for item, (ntitle, nsub) in zip(self._nav_buttons, nav_pairs, strict=True):
                item.set_texts(ntitle, nsub)

            self.btn_github_credit.setText(t["github_footer"])

            if self._ps5_connected:
                ip = self.ip_edit.text().strip()
                self.lbl_sidebar_status.setText(f"● PS5: {ip}\n{self._storage_root}")
                self.lbl_sidebar_status.setStyleSheet("color: #5cc8ff; font-weight: 700;")
                self.btn_connect_sb.setText(f"✓ {t['btn_connected_sidebar']}")
            else:
                self.lbl_sidebar_status.setText(t["status_ready"])
                self.lbl_sidebar_status.setStyleSheet("")
                self.btn_connect_sb.setText(t["btn_connect_sidebar"])

            # Page 1
            self.p1_eyebrow.setText(t["p1_eyebrow"])
            self.p1_title.setText(t["p1_title"])
            self.p1_desc.setText(t["p1_desc"])
            self.c1_title.setText(t["card_src_title"])
            self.c1_hint.setText(t["card_src_hint"])
            self.lbl_game_input.setText(t["lbl_game_input"])
            self.game_edit.setPlaceholderText(t["ph_game_input"])
            self.btn_browse_folder.setText(t["btn_browse_folder"])
            self.btn_browse_file.setText(t["btn_browse_file"])
            self.lbl_output_dir.setText(t["lbl_output_dir"])
            self.btn_browse_out.setText(t["btn_browse"])
            self.c2_title.setText(t["card_preset_title"])
            self.c2_hint.setText(t["card_preset_hint"])
            self.lbl_res.setText(t["lbl_res"])
            self.lbl_fps.setText(t["lbl_fps"])
            self.lbl_layout.setText(t["lbl_layout"])
            self.lbl_hud_pos.setText(t["lbl_hud_pos"])
            self.lbl_framegen.setText(t["lbl_framegen"])
            self.chk_pretranslate.setText(t["chk_pretranslate"])
            self.chk_ffpkg.setText(t["chk_ffpkg"])

            # Page 2
            self.p2_eyebrow.setText(t["p2_eyebrow"])
            self.p2_title.setText(t["p2_title"])
            self.p2_desc.setText(t["p2_desc"])
            self.c_art_title.setText(t["card_art_title"])
            self.c_art_hint.setText(t["card_art_hint"])
            self.lbl_cover_url.setText(t["lbl_cover_url"])
            self.btn_fetch_url.setText(t["btn_fetch_url"])
            self.lbl_cover_file.setText(t["lbl_cover_file"])
            self.btn_browse_cover.setText(t["btn_browse"])
            self.lbl_logo_file.setText(t["lbl_logo_file"])
            self.btn_browse_logo.setText(t["btn_browse"])
            self.btn_apply_art.setText(t["btn_apply_art"])
            self.c_tree_title.setText(t["card_tree_title"])
            self.c_tree_hint.setText(t["card_tree_hint"])

            # Page 3: Mods
            self.p3m_eyebrow.setText(t["p3m_eyebrow"])
            self.p3m_title.setText(t["p3m_title"])
            self.p3m_desc.setText(t["p3m_desc"])
            self.lbl_gb_disabled.setText(t["p3m_disabled_note"])
            self.btn_sub_browse.setText(t["tab_mods_browse"])
            self.btn_sub_local.setText(t["tab_mods_local"])
            self.mod_search_edit.setPlaceholderText(t["ph_mod_search"])
            self.btn_mod_search.setText(t["btn_mod_search"])
            self.btn_mods_prev.setText(t["btn_mods_prev"])
            self.btn_mods_next.setText(t["btn_mods_next"])
            self._rebuild_cat_bar()
            self._update_mods_page_bar()
            self.btn_stage_local_mod.setText(t["btn_stage_local_mod"])
            self.btn_mod_gallery.setText(t["btn_mod_gallery"])
            self.btn_mod_stage.setText(t["btn_mod_stage"])
            self.btn_mod_ftp.setText(t["btn_mod_ftp"])
            self.lbl_local_mods.setText(t["lbl_local_mods"])
            self.lbl_ps5_mods.setText(t["lbl_ps5_mods"])
            self.btn_push_local_mod.setText(t["btn_push_local_mod"])
            self.btn_refresh_ps5_mods.setText(t["btn_refresh_ps5_mods"])
            self.btn_delete_ps5_mod.setText(t["btn_delete_ps5_mod"])
            if self._selected_mod_detail is None:
                self.lbl_mod_title.setText(f"GameBanana · {APP_TITLE}")
                self.lbl_mod_meta.setText(t["mod_select_hint"])

            # Page 4: Deploy
            title_root, data_root = storage_paths(self._storage_root)
            self.p4_eyebrow.setText(t["p4_eyebrow"])
            self.p4_title.setText(t["p4_title"])
            self.p4_desc.setText(t["p4_desc"].format(title_root=title_root, data_root=data_root))
            self.c_conn_title.setText(t["card_conn_title"])
            self.c_conn_hint.setText(t["card_conn_hint"])
            self.lbl_ip_p3.setText(t["ip_label"])
            self.lbl_port_p3.setText(t["port_label"])
            self.lbl_storage_p3.setText(t["lbl_storage"])
            self.btn_connect_p3.setText(t["btn_reconnect_page"] if self._ps5_connected else t["btn_connect_page"])
            self.chk_dry_run.setText(t["chk_dry_run"])
            self.chk_force.setText(t["chk_force"])
            self.lbl_deploy_note.setText(t["deploy_auto_note"])

            cur_idx = self.storage_combo.currentIndex()
            for i in range(self.storage_combo.count()):
                root = str(self.storage_combo.itemData(i))
                lbl_es, lbl_en = STORAGE_LABELS.get(root, (root, root))
                self.storage_combo.setItemText(i, lbl_es if self._lang == "es" else lbl_en)
            if cur_idx >= 0:
                self.storage_combo.setCurrentIndex(cur_idx)

            # Bottom bar
            self.btn_verify.setText(t["btn_verify"])
            self.btn_ftp_only.setText(t["btn_ftp_only"])
            self.btn_build.setText(t["btn_build"])
            self.btn_build_deploy.setText(t["btn_build_deploy"])

        def _select_page(self, idx: int) -> None:
            self.stack.setCurrentIndex(idx)
            for i, item in enumerate(self._nav_buttons):
                item.set_active(i == idx)
            if idx == 2 and DEFAULT_GAMEBANANA_GAME_ID > 0 and not self._mods_loaded_once and not self._is_busy():
                self._mods_loaded_once = True
                self._on_search_mods()

        def _select_mods_subtab(self, idx: int) -> None:
            self.mods_sub_stack.setCurrentIndex(idx)
            for i, btn in enumerate((self.btn_sub_browse, self.btn_sub_local)):
                btn.setProperty("active", "true" if i == idx else "false")
                btn.style().unpolish(btn)
                btn.style().polish(btn)
            if idx == 1:
                self._refresh_local_mods()

        def _on_storage_changed(self, _idx: int) -> None:
            self._storage_root = normalize_storage_root(str(self.storage_combo.currentData() or "/mnt/ext1"))
            self._apply_lang()
            self._refresh_tree()

        def _refresh_tree(self) -> None:
            title_root, data_root = storage_paths(self._storage_root)
            if self.chk_ffpkg.isChecked():
                tree = (
                    f"{self._storage_root}/homebrew/{TITLE_ID}.ffpkg   [ShadowMountPlus UFS2 -> /app0 read-only]\n"
                    f"  ├── eboot.bin\n"
                    f"  ├── {INI_NAME}                       (default offline seed)\n"
                    f"  ├── sce_module/libc.prx\n"
                    f"  ├── sce_sys/{{param.json, icon0.png, pic0.dds, pic1.dds}}\n"
                    f"  ├── game/exefs/\n"
                    f"  ├── game/romfs/\n"
                    f"  └── shader-cache/shader-cache.pack   (offline SPIR-V shaders)\n\n"
                    f"{data_root}/                       [Writable PS5 user data]\n"
                    f"  ├── {INI_NAME}                       (in-game PS5 menu settings)\n"
                    f"  ├── mods/<mod>/romfs/                (writable RomFS mod overlays)\n"
                    f"  ├── saves/user_<ps5_uid>/            (isolated per PS5 user profile!)\n"
                    f"  ├── users.txt / user/save*           (protected user profiles)\n"
                    f"  ├── mesa-cache/\n"
                    f"  └── logs/"
                )
            else:
                tree = (
                    f"{title_root}/\n"
                    f"  ├── eboot.bin\n"
                    f"  ├── {PORT_SLUG}_data_root.txt\n"
                    f"  ├── sce_module/libc.prx\n"
                    f"  └── sce_sys/{{param.json, icon0.png, pic0.dds, pic1.dds}}\n\n"
                    f"{data_root}/\n"
                    f"  ├── {INI_NAME}\n"
                    f"  ├── game/exefs/\n"
                    f"  ├── game/romfs/\n"
                    f"  ├── mods/<mod>/romfs/                (writable RomFS mod overlays)\n"
                    f"  ├── shader-cache/shader-cache.pack\n"
                    f"  ├── saves/user_<ps5_uid>/            (isolated per PS5 user profile!)\n"
                    f"  ├── users.txt / user/save*           (protected user profiles)\n"
                    f"  └── logs/"
                )
            self.tree_box.setPlainText(tree)

        def _open_github_url(self) -> None:
            if GITHUB_URL:
                QDesktopServices.openUrl(QUrl(GITHUB_URL))

        def _open_connect_modal(self) -> None:
            dlg = PS5ConnectDialog(
                self,
                lang=self._lang,
                host=self.ip_edit.text().strip(),
                port=int(self.port_spin.value()),
            )
            if dlg.exec() == QDialog.DialogCode.Accepted and dlg.connected:
                self._ps5_connected = True
                self.ip_edit.setText(dlg.selected_host)
                self.port_spin.setValue(dlg.selected_port)
                self._storage_root = normalize_storage_root(dlg.selected_storage)
                idx = self.storage_combo.findData(self._storage_root)
                if idx >= 0:
                    self.storage_combo.setCurrentIndex(idx)
                self._apply_lang()
                self._refresh_tree()
                self._log(f"[ps5] Connected to {dlg.selected_host}:{dlg.selected_port} (storage={self._storage_root})")

        def _browse_game_folder(self) -> None:
            d = QFileDialog.getExistingDirectory(self, UI_STRINGS[self._lang]["lbl_game_input"])
            if d:
                self.game_edit.setText(d)

        def _browse_game_file(self) -> None:
            f, _ = QFileDialog.getOpenFileName(
                self, UI_STRINGS[self._lang]["lbl_game_input"], "", DECRYPTED_FILE_FILTER
            )
            if f:
                self.game_edit.setText(f)

        def _browse_out_dir(self) -> None:
            d = QFileDialog.getExistingDirectory(self, UI_STRINGS[self._lang]["lbl_output_dir"])
            if d:
                self.out_edit.setText(d)
                self._refresh_local_mods()

        def _browse_cover(self) -> None:
            f, _ = QFileDialog.getOpenFileName(
                self, UI_STRINGS[self._lang]["lbl_cover_file"], "", "Images (*.png *.jpg *.jpeg *.webp)"
            )
            if f:
                self.cover_edit.setText(f)

        def _browse_logo(self) -> None:
            f, _ = QFileDialog.getOpenFileName(
                self, UI_STRINGS[self._lang]["lbl_logo_file"], "", "PNG Images (*.png)"
            )
            if f:
                self.logo_edit.setText(f)

        def _log(self, msg: str) -> None:
            self.log_box.appendPlainText(msg)

        def _is_busy(self) -> bool:
            return self._worker is not None and self._worker.isRunning()

        def _set_busy(self, busy: bool, label: str = "") -> None:
            for b in (
                self.btn_verify,
                self.btn_ftp_only,
                self.btn_build,
                self.btn_build_deploy,
                self.btn_apply_art,
                self.btn_connect_sb,
                self.btn_lang_es,
                self.btn_lang_en,
                self.btn_sub_browse,
                self.btn_sub_local,
                self.btn_stage_local_mod,
                self.btn_push_local_mod,
                self.btn_refresh_ps5_mods,
                self.btn_delete_ps5_mod,
            ):
                b.setEnabled(not busy)
            if DEFAULT_GAMEBANANA_GAME_ID > 0:
                self.btn_mod_search.setEnabled(not busy)
            self.stack.setEnabled(not busy)
            if busy:
                self.btn_mods_prev.setEnabled(False)
                self.btn_mods_next.setEnabled(False)
                self.progress_bar.setValue(0)
                self.progress_bar.setFormat(f"%p% · {label}" if label else "%p%")
                self.progress_bar.show()
            else:
                self._update_mods_page_bar()
                self.progress_bar.hide()

        def _on_progress(self, pct: int, msg: str) -> None:
            self.progress_bar.setValue(max(0, min(100, pct)))
            if msg:
                self._log(msg)

        def _on_fetch_art_url(self) -> None:
            url = self.url_edit.text().strip()
            if not url.startswith(("http://", "https://")):
                self._log(f"[warn] {UI_STRINGS[self._lang]['err_no_art']}")
                return
            try:
                out_dir = Path(tempfile.gettempdir()) / f"{DATA_SLUG}_art_dl"
                out_dir.mkdir(parents=True, exist_ok=True)
                ext = ".png" if url.lower().endswith(".png") else ".jpg"
                dst = out_dir / f"cover{ext}"
                req = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}/{__version__}"})
                with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
                    dst.write_bytes(resp.read())
                self.cover_edit.setText(str(dst))
                self._log(f"[art] Downloaded cover image -> {dst}")
            except Exception as exc:  # noqa: BLE001
                self._log(f"[err] Fetch failed: {exc}")

        def _on_apply_artwork(self) -> None:
            if self._is_busy():
                return
            cover_txt = self.cover_edit.text().strip()
            logo_txt = self.logo_edit.text().strip()
            if not cover_txt or not Path(cover_txt).is_file():
                QMessageBox.warning(self, TITLE_ID, UI_STRINGS[self._lang]["err_no_art"])
                return
            title_dir = Path(self.out_edit.text().strip() or str(default_title_dir()))
            opts = ArtworkOptions(
                cover_image=Path(cover_txt),
                logo_image=Path(logo_txt) if logo_txt and Path(logo_txt).is_file() else None,
            )
            self._set_busy(True, label="Artwork 4K BC7...")

            def _do_art(emit: Callable[[int, str], None]) -> Path:
                if os.name == "nt" and wsl_backend is not None:
                    return wsl_backend.generate_artwork(
                        title_dir,
                        cover_image=opts.cover_image,
                        logo_image=opts.logo_image,
                        progress_cb=emit,
                    )
                return generate_artwork(
                    title_dir,
                    options=opts,
                    progress_cb=emit,
                )

            self._worker = TaskWorker(_do_art)
            self._worker.progress.connect(self._on_progress)
            self._worker.finished_ok.connect(self._on_art_done)
            self._worker.failed.connect(self._on_task_failed)
            self._worker.start()

        def _on_art_done(self, sce_sys: Path) -> None:
            self._set_busy(False)
            self._log(f"[ok] Applied 512x512 icon0.png + 4K BC7 pic0/pic1.dds -> {sce_sys}")

        # ---- Mods Manager & GameBanana (○) ----

        def _local_mods_dir(self) -> Path:
            title_dir = Path(self.out_edit.text().strip() or str(default_title_dir()))
            return title_dir / "mods"

        def _refresh_local_mods(self) -> None:
            self.list_local_mods.clear()
            mdir = self._local_mods_dir()
            if not mdir.is_dir():
                return
            for entry in sorted(mdir.iterdir()):
                if entry.is_dir() and not entry.name.startswith("."):
                    it = QListWidgetItem(entry.name)
                    it.setData(Qt.ItemDataRole.UserRole, str(entry))
                    self.list_local_mods.addItem(it)

        def _on_stage_local_mod(self) -> None:
            if self._is_busy():
                return
            folder = QFileDialog.getExistingDirectory(self, UI_STRINGS[self._lang]["btn_stage_local_mod"])
            if not folder:
                return
            src = Path(folder)
            try:
                staged = stage_unpacked_mod_tree(src, self._local_mods_dir(), mod_name=src.name)
                self._refresh_local_mods()
                self._log(f"[mods] Staged local RomFS mod -> {staged}")
            except Exception as exc:  # noqa: BLE001
                self._log(f"[err] {exc}")
                QMessageBox.warning(self, TITLE_ID, str(exc))

        def _select_mods_category(self, category_id: int, model_name: str = "Mod") -> None:
            if self._is_busy() or DEFAULT_GAMEBANANA_GAME_ID <= 0:
                return
            self._active_category_id = int(category_id)
            self._active_model_name = model_name or "Mod"
            self._mods_page = 1
            self._rebuild_cat_bar()
            self._on_search_mods(reset_page=True)

        def _rebuild_cat_bar(self) -> None:
            if not hasattr(self, "cat_bar_layout"):
                return
            while self.cat_bar_layout.count():
                item = self.cat_bar_layout.takeAt(0)
                w = item.widget() if item is not None else None
                if w is not None:
                    w.deleteLater()
            self._cat_buttons.clear()
            t = UI_STRINGS[self._lang]
            entries: list[tuple[str, int, str]] = []
            total_all = sum(c.item_count for c in self._mods_categories)
            all_lbl = f"{t['all_sections']} ({total_all})" if total_all > 0 else t["all_sections"]
            entries.append(("Mod", 0, all_lbl))
            for cat in self._mods_categories:
                entries.append((cat.model_name, cat.category_id, f"{cat.name} ({cat.item_count})"))

            gb_enabled = DEFAULT_GAMEBANANA_GAME_ID > 0
            for model_name, cid, label in entries:
                btn = QPushButton(label)
                btn.setObjectName("CatTab")
                active = (cid == self._active_category_id and model_name == self._active_model_name) or (
                    cid == 0 and self._active_category_id == 0
                )
                btn.setProperty("active", "true" if active else "false")
                btn.setEnabled(gb_enabled)
                btn.clicked.connect(lambda _c=False, c_id=cid, mn=model_name: self._select_mods_category(c_id, mn))
                self.cat_bar_layout.addWidget(btn)
                self._cat_buttons[(model_name, cid)] = btn
            self.cat_bar_layout.addStretch(1)

        def _update_mods_page_bar(self) -> None:
            if not hasattr(self, "lbl_mods_page_info"):
                return
            t = UI_STRINGS[self._lang]
            total = max(self._mods_total_count, len(self._mods_catalog))
            per_p = max(1, self._mods_per_page)
            total_pages = max(1, (total + per_p - 1) // per_p)
            cur_page = min(max(1, self._mods_page), total_pages)
            self.lbl_mods_page_info.setText(t["page_info_tpl"].format(page=cur_page, pages=total_pages, total=total))
            self.btn_mods_prev.setEnabled(cur_page > 1 and not self._is_busy())
            has_next = (not self._mods_is_complete) or (cur_page < total_pages)
            self.btn_mods_next.setEnabled(has_next and total > 0 and not self._is_busy())

        def _go_mods_page(self, delta: int) -> None:
            if self._is_busy() or DEFAULT_GAMEBANANA_GAME_ID <= 0:
                return
            nxt = max(1, self._mods_page + delta)
            if nxt == self._mods_page:
                return
            self._mods_page = nxt
            self._on_search_mods(reset_page=False)

        def _on_search_mods(self, reset_page: bool = True) -> None:
            if self._is_busy() or DEFAULT_GAMEBANANA_GAME_ID <= 0:
                return
            self._mods_loaded_once = True
            if reset_page:
                self._mods_page = 1
            query = self.mod_search_edit.text().strip()
            sort = str(self.mod_sort_combo.currentData() or "default")
            cat_id = self._active_category_id
            model_name = self._active_model_name
            cur_page = self._mods_page
            need_cats = not self._mods_categories
            self._set_busy(True, label="GameBanana...")

            def _do_search(emit: Callable[[int, str], None]) -> tuple[GameBananaPage, list[GameBananaCategory] | None]:
                emit(20, f"[mods] Querying GameBanana (ID {DEFAULT_GAMEBANANA_GAME_ID}, page {cur_page})...")
                cats: list[GameBananaCategory] | None = None
                if need_cats:
                    try:
                        cats = fetch_categories(DEFAULT_GAMEBANANA_GAME_ID)
                    except Exception:
                        cats = None
                page_res = fetch_mods_page(
                    DEFAULT_GAMEBANANA_GAME_ID,
                    search=query,
                    sort=sort,
                    page=cur_page,
                    per_page=30,
                    category_id=cat_id,
                    model_name=model_name,
                )
                emit(100, f"[mods] Loaded {len(page_res.mods)} mod(s) (total {page_res.total_count}).")
                return page_res, cats

            self._worker = TaskWorker(_do_search)
            self._worker.progress.connect(self._on_progress)
            self._worker.finished_ok.connect(self._on_mods_loaded)
            self._worker.failed.connect(self._on_task_failed)
            self._worker.start()

        def _on_mods_loaded(self, payload: Any) -> None:
            self._set_busy(False)
            if isinstance(payload, tuple) and len(payload) == 2 and isinstance(payload[0], GameBananaPage):
                page_res, cats = payload
                if cats is not None:
                    self._mods_categories = list(cats)
                    self._rebuild_cat_bar()
                mods = list(page_res.mods)
                self._mods_page = page_res.page
                self._mods_per_page = page_res.per_page
                self._mods_total_count = page_res.total_count
                self._mods_is_complete = page_res.is_complete
            elif isinstance(payload, GameBananaPage):
                mods = list(payload.mods)
                self._mods_page = payload.page
                self._mods_per_page = payload.per_page
                self._mods_total_count = payload.total_count
                self._mods_is_complete = payload.is_complete
            else:
                mods = list(payload)
                self._mods_total_count = max(self._mods_total_count, len(mods))
            self._mods_catalog = mods
            self.lbl_mods_count.setText(f"{self._mods_total_count or len(mods)} mod(s)")
            self._update_mods_page_bar()
            if hasattr(self, "mods_grid_scroll"):
                self.mods_grid_scroll.verticalScrollBar().setValue(0)
            self._populate_mods_grid(self._mods_catalog)

        def _populate_mods_grid(self, mods: list[GameBananaMod]) -> None:
            self._mods_render_gen += 1
            cur_gen = self._mods_render_gen
            while self.mods_grid_layout.count():
                item = self.mods_grid_layout.takeAt(0)
                w = item.widget() if item is not None else None
                if w is not None:
                    w.deleteLater()
            self._mod_cards.clear()
            self._mod_thumb_labels.clear()
            self._mod_thumb_workers.clear()

            for idx, mod in enumerate(mods):
                mod_key = (getattr(mod, "model_name", "Mod") or "Mod", mod.mod_id)
                card = ClickableModCard()
                card.setProperty("selected", "true" if mod_key == self._selected_mod_key else "false")
                card.clicked.connect(lambda k=mod_key: self._select_mod(k[1], k[0]))
                clay = QVBoxLayout(card)
                clay.setContentsMargins(10, 10, 10, 10)
                clay.setSpacing(6)

                thumb = AspectThumbWidget(
                    height=136,
                    bg_color="#040b16",
                    fg_color="#9ab4d6",
                    radius=8,
                )
                clay.addWidget(thumb)

                title_lbl = QLabel(mod.name)
                title_lbl.setObjectName("FieldLabel")
                title_lbl.setWordWrap(True)
                title_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                stat_str = f"{mod.downloads:,} DL" if mod.downloads > 0 else f"{mod.views:,} views"
                cat_prefix = f"[{mod.category}] · " if mod.category else ""
                meta_lbl = QLabel(f"{cat_prefix}{mod.submitter or 'Author'} · {stat_str} · {mod.likes} ★")
                meta_lbl.setObjectName("CardHint")
                meta_lbl.setWordWrap(True)
                meta_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                btn_pick = QPushButton("Preview" if self._lang == "en" else "Ver")
                btn_pick.clicked.connect(lambda _checked=False, k=mod_key: self._select_mod(k[1], k[0]))
                clay.addWidget(title_lbl)
                clay.addWidget(meta_lbl)
                clay.addWidget(btn_pick)

                row, col = divmod(idx, 2)
                self.mods_grid_layout.addWidget(card, row, col)
                self._mod_cards[mod_key] = card
                self._mod_thumb_labels[mod_key] = thumb

                if mod.thumb_url:
                    self._start_thumb_load(mod_key, mod.thumb_url, cur_gen)

        def _start_thumb_load(self, mod_key: tuple[str, int], url: str, gen: int) -> None:
            def _load(_emit: Callable[[int, str], None]) -> tuple[int, tuple[str, int], bytes]:
                return gen, mod_key, fetch_image_bytes(url)

            w = TaskWorker(_load)
            w.finished_ok.connect(self._on_thumb_loaded)
            w.start()
            self._mod_thumb_workers.append(w)

        def _on_thumb_loaded(self, payload: tuple[int, tuple[str, int], bytes]) -> None:
            gen, mod_key, raw = payload
            if gen != self._mods_render_gen:
                return
            lbl = self._mod_thumb_labels.get(mod_key)
            if lbl is None:
                return
            px = QPixmap()
            if px.loadFromData(raw):
                lbl.set_pixmap(px)

        def _select_mod(self, mod_id: int, model_name: str = "Mod") -> None:
            if self._is_busy():
                return
            mod_key = (model_name or "Mod", mod_id)
            self._selected_mod_id = mod_id
            self._selected_mod_key = mod_key
            for mkey, card in self._mod_cards.items():
                card.setProperty("selected", "true" if mkey == mod_key else "false")
                card.style().unpolish(card)
                card.style().polish(card)

            self._set_busy(True, label="Mod details...")

            def _load_detail(emit: Callable[[int, str], None]) -> tuple[GameBananaModDetail, bytes]:
                emit(40, f"[mods] Loading {model_name} #{mod_id}...")
                detail = fetch_mod_detail(mod_id, model_name=model_name)
                hero = b""
                if detail.preview_urls:
                    try:
                        hero = fetch_image_bytes(detail.preview_urls[0])
                    except Exception:
                        hero = b""
                return detail, hero

            self._worker = TaskWorker(_load_detail)
            self._worker.progress.connect(self._on_progress)
            self._worker.finished_ok.connect(self._on_mod_detail_loaded)
            self._worker.failed.connect(self._on_task_failed)
            self._worker.start()

        def _on_mod_detail_loaded(self, payload: tuple[GameBananaModDetail, bytes]) -> None:
            self._set_busy(False)
            detail, hero = payload
            self._selected_mod_detail = detail
            mod = detail.mod
            self.lbl_mod_title.setText(mod.name)
            stat_str = f"{mod.downloads:,} DL" if mod.downloads > 0 else f"{mod.views:,} views"
            self.lbl_mod_meta.setText(
                f"{mod.category or mod.model_name} · {mod.submitter} · {stat_str} · {len(detail.preview_urls)} img"
            )
            if hero:
                px = QPixmap()
                if px.loadFromData(hero):
                    self.lbl_mod_preview.set_pixmap(px)
                else:
                    self.lbl_mod_preview.set_placeholder("No preview image")
            else:
                self.lbl_mod_preview.set_placeholder("No preview image")
            self.txt_mod_desc.setPlainText(detail.description_text or "(No description)")
            self.mod_files_combo.clear()
            for gf in detail.files:
                mb = gf.filesize / (1024 * 1024)
                self.mod_files_combo.addItem(f"{gf.filename} ({mb:.1f} MiB)", gf)
            has_files = bool(detail.files)
            self.btn_mod_gallery.setEnabled(bool(detail.preview_urls))
            self.btn_mod_stage.setEnabled(has_files)
            self.btn_mod_ftp.setEnabled(has_files)

        def _on_open_mod_gallery(self) -> None:
            if self._selected_mod_detail and self._selected_mod_detail.preview_urls:
                dlg = ImageGalleryDialog(
                    self,
                    title=self._selected_mod_detail.mod.name,
                    urls=self._selected_mod_detail.preview_urls,
                )
                dlg.exec()

        def _on_install_mod(self, *, push_ftp: bool) -> None:
            if self._is_busy() or self._selected_mod_detail is None:
                return
            gf = self.mod_files_combo.currentData()
            if gf is None:
                return
            host = self.ip_edit.text().strip()
            if push_ftp and not host:
                self._select_page(3)
                QMessageBox.warning(self, TITLE_ID, UI_STRINGS[self._lang]["err_no_ip"])
                return
            mods_dir = self._local_mods_dir()
            mod = self._selected_mod_detail.mod
            self._set_busy(True, label="Installing mod...")

            def _do_mod(emit: Callable[[int, str], None]) -> str:
                staged = download_and_stage_mod(
                    gf,
                    mods_dir,
                    mod_name=mod.name,
                    mod_id=mod.mod_id,
                    progress_cb=emit,
                )
                if push_ftp:
                    emit(92, f"[ftp] Uploading {staged.name} -> PS5 {self._storage_root}...")
                    upload_mod_folder(
                        host,
                        staged,
                        mod_name=staged.name,
                        port=int(self.port_spin.value()),
                        storage_root=self._storage_root,
                        progress_cb=lambda m: emit(95, m),
                    )
                return str(staged)

            self._worker = TaskWorker(_do_mod)
            self._worker.progress.connect(self._on_progress)
            self._worker.finished_ok.connect(
                lambda p: (
                    self._set_busy(False),
                    self._refresh_local_mods(),
                    self._log(f"[ok] Mod ready: {p}"),
                )
            )
            self._worker.failed.connect(self._on_mod_install_failed)
            self._worker.start()

        def _on_mod_install_failed(self, err: str) -> None:
            self._set_busy(False)
            self._log(f"[err] {err}")
            QMessageBox.warning(self, TITLE_ID, err)

        def _on_refresh_ps5_mods(self) -> None:
            if self._is_busy():
                return
            host = self.ip_edit.text().strip()
            if not host:
                self._select_page(3)
                QMessageBox.warning(self, TITLE_ID, UI_STRINGS[self._lang]["err_no_ip"])
                return
            self._set_busy(True, label="PS5 Mods...")

            def _do_list(emit: Callable[[int, str], None]) -> list[dict[str, Any]]:
                emit(40, f"[ftp] Listing mods in {self._storage_root}...")
                return list_remote_mods(
                    host,
                    port=int(self.port_spin.value()),
                    storage_root=self._storage_root,
                )

            self._worker = TaskWorker(_do_list)
            self._worker.progress.connect(self._on_progress)
            self._worker.finished_ok.connect(self._on_ps5_mods_listed)
            self._worker.failed.connect(self._on_task_failed)
            self._worker.start()

        def _on_ps5_mods_listed(self, entries: list[dict[str, Any]]) -> None:
            self._set_busy(False)
            self.list_ps5_mods.clear()
            for entry in entries:
                it = QListWidgetItem(str(entry["name"]))
                it.setData(Qt.ItemDataRole.UserRole, str(entry["name"]))
                self.list_ps5_mods.addItem(it)
            self._log(f"[ftp] Found {len(entries)} mod(s) on PS5 ({self._storage_root}).")

        def _on_push_selected_local_mod(self) -> None:
            if self._is_busy():
                return
            item = self.list_local_mods.currentItem()
            if item is None:
                return
            host = self.ip_edit.text().strip()
            if not host:
                self._select_page(3)
                QMessageBox.warning(self, TITLE_ID, UI_STRINGS[self._lang]["err_no_ip"])
                return
            mod_path = Path(str(item.data(Qt.ItemDataRole.UserRole)))
            self._set_busy(True, label="Upload mod...")

            def _do_push(emit: Callable[[int, str], None]) -> int:
                files = upload_mod_folder(
                    host,
                    mod_path,
                    mod_name=mod_path.name,
                    port=int(self.port_spin.value()),
                    storage_root=self._storage_root,
                    progress_cb=lambda m: emit(60, m),
                )
                return len(files)

            self._worker = TaskWorker(_do_push)
            self._worker.progress.connect(self._on_progress)
            self._worker.finished_ok.connect(
                lambda n: (self._set_busy(False), self._log(f"[ok] Uploaded {n} mod file(s) -> PS5."))
            )
            self._worker.failed.connect(self._on_task_failed)
            self._worker.start()

        def _on_delete_ps5_mod(self) -> None:
            if self._is_busy():
                return
            item = self.list_ps5_mods.currentItem()
            if item is None:
                return
            mod_name = str(item.data(Qt.ItemDataRole.UserRole))
            host = self.ip_edit.text().strip()
            if not host:
                self._select_page(3)
                QMessageBox.warning(self, TITLE_ID, UI_STRINGS[self._lang]["err_no_ip"])
                return
            self._set_busy(True, label="Deleting mod...")

            def _do_del(emit: Callable[[int, str], None]) -> int:
                emit(50, f"[ftp] Removing {mod_name} from PS5...")
                return delete_remote_mod(
                    host,
                    mod_name,
                    port=int(self.port_spin.value()),
                    storage_root=self._storage_root,
                )

            self._worker = TaskWorker(_do_del)
            self._worker.progress.connect(self._on_progress)
            self._worker.finished_ok.connect(
                lambda _n: (
                    self._set_busy(False),
                    self._log(f"[ok] Removed mod '{mod_name}' from PS5."),
                    self._on_refresh_ps5_mods(),
                )
            )
            self._worker.failed.connect(self._on_task_failed)
            self._worker.start()

        # ---- Build, Verify & Deploy ----

        def _on_verify(self) -> None:
            if self._is_busy():
                return
            if os.name == "nt" and wsl_backend is not None:
                self._set_busy(True, label="Verify Kit (WSL2)...")

                def _do_verify(emit: Callable[[int, str], None]) -> str:
                    info = wsl_backend.collect_readiness(progress_cb=emit)
                    report, _ = format_check_report(info, lang=self._lang)
                    return report

                self._worker = TaskWorker(_do_verify)
                self._worker.progress.connect(self._on_progress)
                self._worker.finished_ok.connect(lambda rep: (self._set_busy(False), self._log(str(rep))))
                self._worker.failed.connect(self._on_task_failed)
                self._worker.start()
                return
            report, _ = format_check_report(collect_readiness(), lang=self._lang)
            self._log(report)

        def _resolve_prompts_dir(self, title_dir: Path, layout: str) -> Path:
            local_prompts = title_dir / prompts_dir_name_for_layout(layout)
            if local_prompts.is_dir():
                return local_prompts
            if (title_dir / "romfs-patches-ps").is_dir():
                return title_dir / "romfs-patches-ps"
            return default_cli_prompts_dir(layout)

        def _on_deploy_only(self) -> None:
            if self._is_busy():
                return
            host = self.ip_edit.text().strip()
            dry_run = self.chk_dry_run.isChecked()
            if not dry_run and not host:
                self._select_page(3)
                QMessageBox.warning(self, TITLE_ID, UI_STRINGS[self._lang]["err_no_ip"])
                return
            title_dir = Path(self.out_edit.text().strip() or str(default_title_dir()))
            layout = str(self.layout_combo.currentData() or "western")
            prompts_dir = self._resolve_prompts_dir(title_dir, layout)
            shaders_dir = (
                (title_dir / "shader-cache")
                if (title_dir / "shader-cache" / "shader-cache.pack").is_file()
                else default_shaders_dir()
            )
            use_ffpkg = self.chk_ffpkg.isChecked()
            self._set_busy(True, label="FTP Deploy...")

            def _do_deploy(emit: Callable[[int, str], None]) -> Any:
                if use_ffpkg:
                    ffpkg_path = title_dir.parent / f"{TITLE_ID}.ffpkg"
                    return deploy_ffpkg(
                        host,
                        int(self.port_spin.value()),
                        ffpkg_path,
                        storage_root=self._storage_root,
                        dry_run=dry_run,
                        progress_cb=lambda m: emit(50, m),
                    )
                return deploy_full_title(
                    host,
                    int(self.port_spin.value()),
                    title_dir,
                    storage_root=self._storage_root,
                    prompts_dir=prompts_dir,
                    prompts_layout=layout,
                    shader_cache_dir=shaders_dir,
                    force=self.chk_force.isChecked(),
                    dry_run=dry_run,
                    progress_cb=lambda m: emit(50, m),
                )

            self._worker = TaskWorker(_do_deploy)
            self._worker.progress.connect(self._on_progress)
            self._worker.finished_ok.connect(self._on_deploy_done)
            self._worker.failed.connect(self._on_task_failed)
            self._worker.start()

        def _on_deploy_done(self, res: Any) -> None:
            self._set_busy(False)
            self._log(
                f"[ok] FTP deploy complete: {len(res.uploaded)} uploaded, {len(res.skipped)} skipped "
                "(saves/user_<uid>/ protected)."
            )

        def _on_build(self, *, deploy_after: bool) -> None:
            if self._is_busy():
                return
            err_key = validate_decrypted_input(self.game_edit.text())
            if err_key is not None:
                self._select_page(0)
                QMessageBox.warning(self, TITLE_ID, UI_STRINGS[self._lang][err_key])
                return
            cover_txt = self.cover_edit.text().strip()
            logo_txt = self.logo_edit.text().strip()
            if not (cover_txt and Path(cover_txt).is_file() and logo_txt and Path(logo_txt).is_file()):
                self._select_page(1)
                self._log(f"[warn] {UI_STRINGS[self._lang]['err_need_cover_logo']}")
                QMessageBox.warning(self, TITLE_ID, UI_STRINGS[self._lang]["err_need_cover_logo"])
                return
            if deploy_after and not self.chk_dry_run.isChecked() and not self.ip_edit.text().strip():
                self._select_page(3)
                QMessageBox.warning(self, TITLE_ID, UI_STRINGS[self._lang]["err_no_ip"])
                return

            game_source = Path(self.game_edit.text().strip()).expanduser()
            title_dir = Path(self.out_edit.text().strip() or str(default_title_dir()))
            res = str(self.res_combo.currentData() or DEFAULT_RES)
            hz = int(self.fps_combo.currentData() or DEFAULT_FPS_CAP)
            hud_pos = str(self.hud_pos_combo.currentData() or DEFAULT_HUD_POS)
            fps_hud = hud_pos != "off"
            frame_gen = str(self.framegen_combo.currentData() or "off") if SUPPORTS_FRAMEGEN else "off"
            layout = str(self.layout_combo.currentData() or "western")
            use_ffpkg = self.chk_ffpkg.isChecked()
            include_shaders = self.chk_pretranslate.isChecked()
            artwork_opts = ArtworkOptions(cover_image=Path(cover_txt), logo_image=Path(logo_txt))
            self._set_busy(True, label="PS5 Build...")

            def _do_build(emit: Callable[[int, str], None]) -> Any:
                emit(10, f"[build] Building {TITLE_ID} ({res} @ {hz}Hz, hud={hud_pos}, storage={self._storage_root})...")
                ffpkg_out: Path | None = None
                resolved_shaders_dir = (
                    (title_dir / "shader-cache")
                    if (title_dir / "shader-cache" / "shader-cache.pack").is_file()
                    else default_shaders_dir()
                )
                resolved_prompts_dir = self._resolve_prompts_dir(title_dir, layout)

                if os.name == "nt" and wsl_backend is not None:
                    if DEFAULT_PS_PROMPTS_MOD is not None:
                        ensure_default_ps_prompts_mod(
                            title_dir / "mods",
                            spec=DEFAULT_PS_PROMPTS_MOD,
                            progress_cb=emit,
                        )
                    ffpkg_target = (title_dir.parent / f"{TITLE_ID}.ffpkg") if use_ffpkg else None
                    built = wsl_backend.run_wsl_build(
                        game_dir=game_source,
                        title_dir=title_dir,
                        res=res,
                        hz=hz,
                        frame_gen=frame_gen,
                        fps_hud=fps_hud,
                        fps_hud_pos=hud_pos,
                        storage_root=self._storage_root,
                        include_prompts=False,
                        prompts_layout=layout,
                        include_shaders=include_shaders,
                        cover_image=artwork_opts.cover_image,
                        logo_image=artwork_opts.logo_image,
                        pack_ffpkg=use_ffpkg,
                        out_ffpkg=ffpkg_target,
                        progress_cb=emit,
                    )
                    if use_ffpkg:
                        ffpkg_out = built
                else:
                    run_build_pipeline(
                        game_dir=game_source,
                        title_dir=title_dir,
                        res=res,
                        hz=hz,
                        frame_gen=frame_gen,
                        fps_hud=fps_hud,
                        fps_hud_pos=hud_pos,
                        storage_root=self._storage_root,
                        include_prompts=True,
                        prompts_layout=layout,
                        include_shaders=include_shaders,
                        artwork_options=artwork_opts,
                        keys_path=None,
                        log_cb=lambda m: emit(50, m),
                    )
                    effective_game = game_source
                    if effective_game.is_file() or not (effective_game / "exefs").is_dir():
                        effective_game = resolve_game_source(
                            effective_game,
                            work_dir=title_dir.parent / "extracted-dumps",
                            upstream_root=resolve_upstream_root(),
                            keys_path=None,
                            log_cb=lambda m: emit(65, m),
                        )
                    if include_shaders and (title_dir / "shader-cache" / "shader-cache.pack").is_file():
                        resolved_shaders_dir = title_dir / "shader-cache"

                    if use_ffpkg:
                        emit(72, f"[ffpkg] Packing All-in-One UFS2 {TITLE_ID}.ffpkg...")
                        romfs_idx = next(
                            (
                                p
                                for p in (
                                    title_dir / "romfs-index.bin",
                                    title_dir / ".work" / "build" / PORT_SLUG / "romfs-index.bin",
                                    PROJECT_ROOT / "build" / PORT_SLUG / "romfs-index.bin",
                                )
                                if p.is_file()
                            ),
                            None,
                        )
                        ffpkg_out = build_ffpkg(
                            title_dir,
                            game_dir=effective_game,
                            romfs_index=romfs_idx,
                            shader_cache_dir=resolved_shaders_dir if include_shaders else None,
                            progress_cb=lambda m: emit(84, m),
                        )

                if deploy_after:
                    emit(90, f"[ftp] Deploying to PS5 ({self._storage_root})...")
                    if use_ffpkg and ffpkg_out is not None:
                        deploy_ffpkg(
                            self.ip_edit.text().strip(),
                            int(self.port_spin.value()),
                            ffpkg_out,
                            storage_root=self._storage_root,
                            dry_run=self.chk_dry_run.isChecked(),
                            progress_cb=lambda m: emit(95, m),
                        )
                    else:
                        deploy_full_title(
                            self.ip_edit.text().strip(),
                            int(self.port_spin.value()),
                            title_dir,
                            storage_root=self._storage_root,
                            prompts_dir=resolved_prompts_dir,
                            prompts_layout=layout,
                            shader_cache_dir=resolved_shaders_dir if include_shaders else None,
                            force=self.chk_force.isChecked(),
                            dry_run=self.chk_dry_run.isChecked(),
                            progress_cb=lambda m: emit(95, m),
                        )
                emit(100, "[ok] Pipeline complete!")
                return ffpkg_out or (title_dir / "eboot.bin")

            self._worker = TaskWorker(_do_build)
            self._worker.progress.connect(self._on_progress)
            self._worker.finished_ok.connect(self._on_build_done)
            self._worker.failed.connect(self._on_task_failed)
            self._worker.start()

        def _on_build_done(self, _res: Any) -> None:
            self.progress_bar.setValue(100)
            self._set_busy(False)
            self._refresh_local_mods()
            self._log("[ok] PS5 build pipeline finished cleanly!")

        def _on_task_failed(self, err: str) -> None:
            self._set_busy(False)
            self._log(f"[err] {err}")

    return PS5PortBuilderWindow


def launch_gui(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"{APP_TITLE} — {APP_NAME}")
    parser.add_argument("--lang", choices=("es", "en"), default=None)
    parser.add_argument("--no-modal", action="store_true", help="Skip startup PS5 FTP modal")
    args, qt_args = parser.parse_known_args(argv)

    from PyQt6.QtGui import QFont  # noqa: PLC0415
    from PyQt6.QtWidgets import QApplication  # noqa: PLC0415

    app = QApplication([sys.argv[0], *qt_args])
    app.setStyle("Fusion")
    app.setFont(QFont("Noto Sans", 10))
    win_cls = _build_qt_classes()
    win = win_cls(lang=args.lang, show_connect_modal=not args.no_modal)
    win.show()
    return int(app.exec())


main = launch_gui


if __name__ == "__main__":
    raise SystemExit(launch_gui())
