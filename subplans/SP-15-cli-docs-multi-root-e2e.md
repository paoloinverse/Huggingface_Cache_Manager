# SP-15 — CLI, Documentation & Multi-Tree End-to-End Validation

| Field | Value |
|---|---|
| **Wave** | 7 (Delivery) |
| **Milestones** | M13 |
| **Depends on** | SP-14 |
| **Blocks** | release v0.2 |
| **Status** | 📋 Planned |

## Goal
Ship the multi-tree feature: headless CLI/JSON schema for all roots, README documentation a newbie can follow, regenerated live-cache report, and a slow end-to-end suite that exercises discovery → scan → tree → operations across every root kind without ever mutating the live cache.

## Read first
SP-11..SP-14 handoff notes in `tracking.md`; SP-10 deliverables (`install.sh`, README, `scripts/report_real_cache.py`, `tests/test_e2e.py`); master plan §8 edge-case matrix.

## Deliverables
| Path | Content |
|---|---|
| `src/hf_analyst/main.py` | `--scan-only` multi-root JSON; `--root KIND:PATH` (repeatable); `--no-auto-roots`; `--cache` legacy single-root; `--self-test` prints `roots=N models=…` |
| `scripts/report_real_cache.py`, `docs/real-cache-scan.md` | roots table + per-root totals in the report; regenerate read-only |
| `README.md` | "Supported cache trees" section, add/manage trees, per-tree operations matrix, config keys, caveats |
| `tests/test_e2e.py` (slow additions), `tests/test_main_cli.py`, `tests/conftest.py` | multi-root lifecycle, CLI flags/JSON, live read-only checks, performance smoke |
| `tracking.md` | final state, release checklist v0.2, ADL-50 |

## Requirements

### CLI & JSON (`main.py`)
1. `--scan-only` (no `--cache`, no `--root`) scans **all discovered roots** via `scan_roots(discover_roots(config), config=config)` and prints `CacheScan.to_json()`:
   - top-level keeps existing keys (`cache_root` = primary HF root, `real_root`, `mount`, `models`, `hub_blobs`, `total_unique_bytes`, `total_logical_bytes`, `scanned_at`, `duration_s`, `warnings`, `read_only`, `source`) **plus** `roots: [ModelRoot…]`; models carry `root_id`, `root_kind`, `layout`; hub blobs carry `root_id`. Totals are across roots.
   - `--cache ROOT` keeps the legacy single-root behaviour: `scan_cache(ROOT, config)` (JSON now includes the one synthetic root entry; existing CLI tests updated).
2. New flags:
   - `--root KIND:PATH` (repeatable) — adds a user root for this run only (not saved to config): kinds accepted `hf_cache`, `hf_cache_external`, `unsloth`, `lmstudio`, `models_folder` (aliases `hf`, `hf_external`, `models`). Normalise HF paths (`normalize_root_path`), mark `user_defined=True`, `source="cli"`. Malformed value / unknown kind / empty path → argparse error, exit 2.
   - `--no-auto-roots` — sets `config.auto_roots=False` for this run (primary HF root + `--root` + config user roots still scanned).
   - `--cache` and `--root` together: `--cache` overrides the primary HF root path, `--root` extras are appended (documented).
3. `--self-test` (offscreen GUI smoke): first scan line gains `roots=<len(scan.roots)>` and per-root counts, e.g. `[self-test] roots=2 root=<primary> source=… models=N complete=… partial=… aborted=… unknown=… scan_time=…ms`; exit 0 only when every enabled existing root was scanned without failure. With no other roots present the live line still shows `roots=1 models=4`.
4. `--scan-only` remains Qt-free (import guard test); unknown flags exit 2.

### Report & docs
5. `scripts/report_real_cache.py`: render a "Cache trees" table (label, kind, path, source, layout, models, unique/logical bytes, RO, warnings) from the multi-root JSON, then the existing per-model tables (models grouped/annotated with root label); `--out` default `docs/real-cache-scan.md`; regenerate the doc read-only from the live cache (on this machine it should show the HF root; any Unsloth/LM Studio folder that exists is listed with 0+ models).
6. `README.md`:
   - "Supported cache trees" table: kind · auto-detected locations (HF primary: existing discovery; Unsloth Studio/Desktop: `~/.unsloth/studio/models`, `UNSLOTH_STUDIO_HOME`, `UNSLOTH_HOME`, studio HF cache; LM Studio: `~/.lmstudio/models`, `settings.json downloadsFolder`, legacy `~/.cache/lm-studio/models`, Flatpak; external HF cache; generic models folder) · override config key · layout · operations supported.
   - "Adding a tree": `+ Add tree` menu, `Manage trees…` dialog, config keys `unsloth_models_path`, `lmstudio_models_path`, `extra_roots`, `auto_roots`, `disabled_root_ids`; chips bar / root rows; root context menu.
   - Operations matrix: Move (both styles) all trees (note symlink caveat for LM Studio/Unsloth); Delete all trees (folder models: dir delete, unlink-only default for symlinked dirs, no shared-blob refs); Redownload HF-layout trees only; read-only gating per tree.
   - Update screenshots/description ("tree with root nodes"), troubleshooting, config import/export includes trees, known limits (folder layouts have no snapshot/commit history, state detection is heuristic, LM Studio `hub/models` metadata not scanned).
   - Every command copy-pasteable and verified against this repo's paths (as SP-10 did).
7. `docs/real-cache-scan.md` regenerated with the roots section; live cache untouched (read-only).

### End-to-end & performance (`tests/test_e2e.py`, slow marker)
8. Multi-root synthetic lifecycle (tmp `home` + fixtures):
   - Build: HF shared-blob cache (2 models, shared blob), external HF cache copy (1 model), Unsloth models folder (`org/model` with config.json+gguf, flat model), LM Studio folder (`publisher/model/*.gguf` + `model.yaml`, one `*.incomplete` partial), generic models folder (flat + publisher models), plus a missing user root and a nested/duplicate root.
   - `discover_roots(config, home=tmp_home, env=...)` detects the roots in the documented order with correct kinds/sources; `scan_roots()` merges them with per-root totals; `CacheScan.to_json()`/`from_json()` round-trip.
   - `CacheTreeModel` renders one root row per tree; check root → all models; `checked_models_by_root()`; proxy root filter + search `lmstudio` / `Q8_0`.
   - Operations: delete an LM Studio model (measured bytes freed, other roots byte-identical), delete an HF model (shared blob kept, survivor COMPLETE — SP-09 rules intact), Move & Symlink an Unsloth model to a tmp "cold" dir (destination complete, source path symlink, rescan COMPLETE/COLD), Prune & Move an LM Studio model, redownload only the HF-root partial model with mocked `snapshot_download`, read-only root gating, journal recovery across two HF roots.
9. Live read-only checks: `discover_roots(Config())` + `scan_roots()` on the real home scan the live HF cache (4 models, same totals as SP-10) without mutation; `--scan-only` JSON has `roots` with the HF root; `--self-test` exit 0; `--scan-only --cache <live hub>` still works (read-only).
10. Performance smoke (assert generous bounds, not brittle): discovery of live home < 0.5 s; live HF root scan < 0.5 s; synthetic folder root with 100 model dirs / 1 000 files scans < 2 s; no traversal outside the configured roots (assert scanned model paths are all under the fixture roots); cancel token stops a multi-root scan between roots (`Cancelled`).
11. Backward compatibility: full `pytest -q` (existing 526 + new tests) passes; old config JSON loads; old `--cache` JSON keys still present; no Qt import in `roots.py`/`folders.py`/`multiscan.py` (scaffold guard extended); `pytest -m slow -q` passes; `bash -n install.sh`/`--dry-run` unaffected.
12. Release: update `tracking.md` release checklist (v0.2), commit & push; update `subplans/00-index.md` statuses.

## Acceptance criteria
- [ ] `pytest -q` passes (all existing + new tests); `pytest -m slow -q` passes
- [ ] `QT_QPA_PLATFORM=offscreen .venv/bin/python -m hf_analyst --self-test` exits 0 and logs `roots=… models=…`
- [ ] `.venv/bin/python -m hf_analyst --scan-only` prints JSON with `roots` array and tagged models; `--root lmstudio:/tmp/... --no-auto-roots` includes that root; malformed `--root` exits 2; `--scan-only --cache <dir>` still works
- [ ] `docs/real-cache-scan.md` shows the roots table + live numbers (4 models, `total_unique_bytes` 170 383 921 172) and was generated read-only
- [ ] README "Supported cache trees" + "Adding a tree" sections present and every command verified; operations matrix accurate
- [ ] E2E multi-root lifecycle passes (discover → scan → tree → delete/move/redownload per root → rescan), live cache byte-identical before/after
- [ ] Performance bounds met on the live cache; no scan outside configured roots
- [ ] `git status` clean after commit/push; release checklist v0.2 appended to `tracking.md`

## Test plan
`test_main_cli.py`: `--scan-only` multi-root JSON schema; `--root` parsing (aliases, invalid, repeatable), `--no-auto-roots`, `--cache` compat; `--self-test` line format (subprocess/offscreen as existing).
`test_e2e.py` (slow): the lifecycle above; live read-only scans; performance smoke; no-mutation assertion (hash-tree of live hub before/after in the read-only tests, or mtime/size snapshot); `report_real_cache.py` on synthetic multi-root cache renders roots table.
`tests/conftest.py`: shared builders for `lmstudio_models`, `unsloth_models`, `generic_models`, `external_hf_cache`, `multi_root_home`.

## Out of scope
New layout support beyond the five root kinds; cloud/remote caches; scanning Ollama/Hermes (could be future kinds via `MODELS_FOLDER` user roots); installer changes (no new dependencies).

## Risks & notes
- **Live cache safety**: all destructive tests use tmp fixtures; live tests only scan. Never run delete/move against `~/.cache/huggingface/hub` in tests.
- **Performance**: folder walking must stay shallow (enumeration ≤ 2 levels); if a user adds a huge unrelated directory as a models folder, scanning must still be bounded (skip hidden, depth cap, no content reads except ≤256 KiB config/model.yaml); document.
- **CLI schema stability**: additive keys only; keep `cache_root`/`models`/`total_unique_bytes` so existing scripts keep working.
- `--root` must not save to config; only UI actions persist.
- README must not promise features not implemented (e.g. redownload for LM Studio).

## Handoff
Append final state (SP-00..SP-15 ✅, M1..M13, test counts, live scan numbers with roots) and release checklist v0.2 to `tracking.md`; commit/push per project convention.
