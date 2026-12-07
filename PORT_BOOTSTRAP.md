# Bayonetta 2 — PS5 Port Bootstrap (`PPSA99205`)

- **Slug:** `bayo2` | **Scenario:** `monolithic_platform`
- **Builder App:** `PS5Bayo2Builder` (`BAYO2_*` env vars)
- **Remote Data Root:** `<storage>/bayo2-ps5/` (`/data`, `/mnt/ext1`, `/mnt/ext0`, `/mnt/usb0`)
- **Remote Title Root:** `<storage>/homebrew/PPSA99205/`
- **Runtime INI:** `bayo2.ini` | **CODE_BASE:** `0x40000000` | **FMEM:** `1024 MiB`
- **Playbook:** [docs/GOLDEN_RULE.es.md](docs/GOLDEN_RULE.es.md) · [docs/GOLDEN_RULE.md](docs/GOLDEN_RULE.md)

## First Steps
1. Run `python3 scripts/preflight_audit.py <dump-folder-or-file>` (works standalone on `.nup`/`.nx`/`.zip`).
2. Verify local tests immediately: `pytest -q`.
3. Link the PS5 SDK via `python3 scripts/setup_ps5_sdk.py --sdk-src <path-to-ps5-sdk>`.
4. Build & deploy (`python3 -m builder.cli --build --deploy-ftp <PS5_IP> --storage /mnt/ext1`).
5. Run autonomous testing with `scripts/ps5_test_harness.py` following Phases 0 -> 5 in `docs/GOLDEN_RULE.md`.
