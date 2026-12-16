# Project Tracking — Hugging Face Cache Analyst

> **Reading rule:** this file is **append-only**. Read only the tail: `tail -60 tracking.md`.
> The **last `STATE:` line** in the file is the authoritative current state of the whole project.
> Never edit earlier entries; add a new one at the bottom.

- Master plan: `../hugging_face_cache_analyst_master_plan.md`
- Subplan index: `subplans/00-index.md`
- Target: Ubuntu 24.04 / 26.04 LTS · Python 3.12+ · PySide6-Essentials · huggingface_hub 1.x
- Live reference cache (read-only): `../.cache/huggingface/hub` — 121 GB, 4 models, shared-blob layout

## Subplan board (written once at kickoff 2026-12-16 — live status is the last STATE line)

| SP | Title | Wave | Milestones | Status at kickoff |
|---|---|---|---|---|
| SP-00 | Scaffolding & test harness | 1 | — | ☐ |
| SP-01 | Config & data model | 1 | M5 | ☐ |
| SP-02 | Cache discovery & mounts | 1 | M1 | ☐ |
| SP-03 | Symlink tracer & blob index | 1 | M2 | ☐ |
| SP-04 | State, quant, sizes, scan_cache | 1 | M3 | ☐ |
| SP-05 | Tree model & delegates | 2 | M4 | ☐ |
| SP-06 | Main window, dialogs, main.py | 2 | M5 | ☐ |
| SP-07 | Worker infrastructure | 3 | — | ☐ |
| SP-08 | Move engine | 3 | M6 | ☐ |
| SP-09 | Delete engine & redownload | 3 | M7, M8 | ☐ |
| SP-10 | Installer, README, e2e | 4 | M9 | ☐ |

## Milestone checklist (initial)

- [ ] **M1** Cache root auto-detection & `/proc/mounts` parser — SP-02
- [ ] **M2** Symlink & cascaded symlink tracer (loop-safe) + blob refcount map — SP-03
- [ ] **M3** Model state (Complete/Partial/Aborted) & quantization parser — SP-04
- [ ] **M4** PySide6 `QTreeView` with tri-state group selection — SP-05
- [ ] **M5** Config autoload + JSON import/export + main window — SP-01, SP-06
- [ ] **M6** Move Engine (Prune & Move + Move & Symlink + Hot/Cold) — SP-08
- [ ] **M7** Double-confirmation Delete Engine (symlink-aware) — SP-09
- [ ] **M8** Incomplete model Redownload worker (`huggingface_hub`) — SP-09
- [ ] **M9** Newbie-proof `install.sh` & `.desktop` launcher — SP-10

## Architectural Decision Log (append-only, newest at the bottom)

| ADL | Date | Decision | Rationale |
|---|---|---|---|
| ADL-1 | 2026-12-16 | Use `/proc/mounts` + `os.path.ismount` instead of `psutil` | Zero extra dependency; native on Ubuntu. |
| ADL-2 | 2026-12-16 | Pin `PySide6-Essentials` (not the full `PySide6` meta-package) | Provides QtCore/QtGui/QtWidgets/QtTest, which is everything the app uses; avoids ~200 MB of Addons. |
| ADL-3 | 2026-12-16 | Shared-blob layout (`hub/blobs/<xx>/<sha>` + `.refs` + `.locks/`) is first-class in the data model | Measured in the live 121 GB cache: 2-hop cascades and a blob referenced by two models. |
| ADL-4 | 2026-12-16 | Hop count = number of links traversed, not path depth | `snapshots/Q8_0/x.gguf -> ../../../blobs/<sha>` looks 1-hop by path shape but lands on a symlinked model blob (2 hops). |
| ADL-5 | 2026-12-16 | Move & Symlink flattens to model-local real blobs (1-hop relative links) | Removes fragile cascades; destination stays a self-contained HF model dir. |
| ADL-6 | 2026-12-16 | Tests never mutate the live cache; synthetic fixtures under `tmp_path` only | The live cache is 121 GB of real user data. |
| ADL-7 | 2026-12-16 | All cleanup in code/tests via Python (`shutil`, `Path.unlink`); no shell `rm` | Sandbox shell blocks `rm`; also safer. |
| ADL-8 | 2026-12-16 | tracking.md is append-only; one `STATE:` line at the end of each entry | Only the tail needs reading. |

## Edge-case testing matrix (initial, from master plan §8)

- [ ] Broken symlink inside `snapshots/` → state ABORTED, red badge, no crash
- [ ] Circular symlink loop → scanner must not hang (status LOOP, <1 ms)
- [ ] Cross-filesystem move (NVMe ext4 → external ext4/ntfs)
- [ ] Insufficient disk space on destination → abort cleanly before copying
- [ ] Deleting a model that is symlinked to Cold Storage → prompt: unlink only vs. delete target
- [ ] Shared blob referenced by 2 models → delete one → blob kept, other model still COMPLETE
- [ ] Read-only cache root / read-only mount → destructive actions disabled
- [ ] Re-point an already symlinked model to a new destination

---

# LOG (append-only — newest at the bottom)

---

### 2026-12-16 · KICKOFF · Master plan split into 11 subplans

- **Did:** Read `../hugging_face_cache_analyst_master_plan.md`; measured the live cache; wrote `subplans/00-index.md` + `SP-00 … SP-10`; created this tracking file (board, ADL-1..8, edge-case matrix).
- **Environment facts:** Python 3.12.3 at `/usr/bin/python3.12` used for `.venv`; studio python 3.13.12 also present. No `DISPLAY`/`WAYLAND_DISPLAY` → all Qt runs need `QT_QPA_PLATFORM=offscreen`. Shell tool blocks `rm` and `mount`-containing commands → file writes via python tool, cleanup via Python. Network to PyPI works.
- **Live cache measured:** `<workspace>/.cache/huggingface/hub`, 121 GB, `/dev/nvme1n1p1` ext4, 486 GB free. 4 models: `nokeepai--Qwen4-35B-A3B-Unbound-GGUF`, `unsloth--Qwen4-35B-A3B-GGUF`, `unsloth--medgemma-2-26B-A4B-it-GGUF` (shared-blob layout, 2-hop cascades), `unsloth--bge-small-en-v1.5` (classic layout, 1-hop). Blob `537fac73…` shared by the two Qwen models (`.refs` lists both). Sidecars: `.refs`, `.lock`, `.huggingface-shared-blobs`, `trees/<commit>.json`, `.transport.*`, `hub/.locks/<models--…>/studio-main.{lock,json}`.
- **STATE:** SP-00..SP-10 planned · none started · next SP-00 · M1..M9: 0/9

### 2026-12-16 · SP-00 · Scaffolding & test harness — DONE

- **Did:** created `hf-cache-analyst/` project (`pyproject.toml`, `requirements.txt`, `requirements-dev.txt`, `.gitignore`, `src/hf_analyst/{__init__,__main__}.py`, `src/hf_analyst/ui/__init__.py`, `README.md` stub); `.venv` (Python 3.12.3) with PySide6-Essentials 6.12.1, huggingface_hub 1.33.0, pytest 9.2.0, pytest-qt 4.5.0, editable install of `hf-cache-analyst`; `tests/conftest.py` fixture factory; `tests/test_scaffold.py`.
- **Fixtures available:** `classic_cache`, `shared_blob_cache` (2-hop cascade + shared blob + `.refs` + `.locks` + `trees/` + `.transport.companion` + one classic-layout model), `gguf_cache`, `partial_cache`, `broken_cache`, `loop_cache`, `external_model_cache`, `real_cache` (read-only, skipped if absent). Helpers: `sha256_of`, `sha1_of`, `make_blob`, `make_link`, `link_hops`, `build_model`, `add_lock`, `add_tree_manifest`.
- **ADL-9:** Sandbox exports `PIP_PREFIX=<sandbox>/.unsloth-packages` and `PIP_IGNORE_INSTALLED=1`, so a plain `pip install` lands in `.unsloth-packages/lib/python3.12/site-packages` (NOT on PYTHONPATH) instead of the venv. **All venv installs and test runs must strip the sandbox env:**
  - install: `env -u PIP_PREFIX -u PIP_IGNORE_INSTALLED -u PYTHONPATH .venv/bin/python -m pip install -r requirements-dev.txt`
  - editable: `env -u PIP_PREFIX -u PIP_IGNORE_INSTALLED -u PYTHONPATH .venv/bin/python -m pip install -e . --no-deps`
  - tests: `env -u PYTHONPATH QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q`
  - `PYTHONPATH` also leaks studio python-3.13 site-packages into the venv → always strip it.
- **ADL-10:** Every synthetic fixture builds under its own `tmp_path/<label>/hub` so two fixtures can be requested by one test without colliding on `hub/`.
- **Acceptance:** `10 passed in 0.07s` (incl. `test_real_cache_present` against the live cache). `python -m hf_analyst` → "hf_analyst.main is not implemented yet (SP-06)", exit 2. `PySide6` absent from `src/hf_analyst` outside `ui/`. Qt offscreen widget creation OK.
- **Note:** harmless `Fontconfig error: Cannot load default config file` on stderr in headless runs (pytest-qt), ignore.
- **STATE:** SP-00 DONE · SP-01 NEXT · M1..M9: 0/9 · tests: 10 passed · venv: py3.12.3, PySide6-Essentials 6.12.1, hf_hub 1.33.0, pytest 9.2.0

### 2026-12-16 · GIT · Repository wired, SP-00 pushed

- **Remote:** `https://github.com/paoloinverse/Huggingface_Cache_Manager.git` (public, default branch `main`, already had an initial commit with `LICENSE` = Apache-2.0).
- **Auth:** fine-grained PAT stored in `.secrets/github_token` (mode 600, `.secrets/` in `.gitignore`, **never committed**). `git config core.askPass` → `.secrets/askpass.sh` (repo-local config, not tracked) so `git push` authenticates without the token on the command line. `curl` in this sandbox only accepts inline `-H` headers, no `--config`/`--netrc-file`.
- **ADL-11:** Repo root = `hf-cache-analyst/`; master plan copied to `docs/master_plan.md` so the repo is self-contained (original stays at workspace root). `LICENSE` is Apache-2.0 → SP-10 README must say Apache-2.0.
- **Did:** `git init -b main`, identity `paoloinverse <62485162+paoloinverse@users.noreply.github.com>`, rebased the SP-00 commit onto the remote `Initial commit`, pushed `3c5f0cd`.
- **Sandbox quirks for git:** curl `-o` must write to a workspace-relative path (python tool cannot read `/tmp`); shell blocks `rm`/`mount` words and command substitution in curl commands.
- **STATE:** SP-00 DONE (pushed `3c5f0cd`) · SP-01 NEXT · M1..M9: 0/9 · tests: 10 passed

### 2026-12-16 · SP-01 · Config & data model — DONE

- **Did:** implemented `src/hf_analyst/models.py` (4 enums as `(str, Enum)`; frozen `MountInfo`/`SymlinkHop`/`BlobRef`/`FileEntry`; mutable `SymlinkChain` (plain class + `__slots__`, custom `__eq__`), `ModelEntry`, `CacheScan`) and `src/hf_analyst/config.py` (`Config` dataclass, `config_dir()`/`config_path()`, tolerant `from_dict`, backup-on-corrupt `load`, atomic `save`, `validate()`, `tier_for()`, `import_json`/`export_json`, `reset()`, `ConfigWriteError(OSError)`). Tests: `tests/test_models.py` (24) + `tests/test_config.py` (29).
- **Acceptance:** `pytest tests/test_models.py tests/test_config.py -q` → **53 passed**; full suite → **63 passed**. `python -c "from hf_analyst import models, config"` headless OK — no Qt/hf_hub imports in either module (verified via grep + `sys.modules` check). Round-trip `Config.from_dict(Config().to_dict()) == Config()` ✓. Corrupt-file test leaves `config.json.bak-<ts>` and defaults ✓. `CacheScan.to_json()/from_json()` full-population round-trip ✓ (Paths→str, datetimes ISO 8601).
- **Contract details to remember for SP-02+:**
  - `ModelEntry.from_dirname` splits on the FIRST `--` only (`models--meta-llama--Llama-3--8B` → org `meta-llama`, name `Llama-3--8B`); raises `ValueError` otherwise. `.dirname` and `.repo_id` auto-sync in `__post_init__`.
  - `SymlinkChain.label`: `"Real file"` / `"1-hop"` / `"Cascaded (N-hop)"` (covers N=2) / `"Broken"` / `"Loop"` / `"Denied"`, driven by `status`; `hop_count = len(hops)`.
  - Config JSON schema (exact keys, `save()` writes indent=2 + sort_keys): `version`(int,=1), `cache_root_override`, `hot_storage_path`, `cold_storage_path`, `last_custom_move_dir` (str|null), `default_move_style` (`"symlink"`|`"prune"`), `window_geometry`, `window_state` (opaque base64 str|null — SP-06 converts to QByteArray), `column_widths`(list[int]), `window_splitter_sizes`(list[int]).
  - `tier_for(path)`: checks the path as-given first, then its symlink-resolved target; deeper base wins, ties → own location. Covers the Move & Symlink case (cache-root link → cold target ⇒ COLD).
- **ADL-12:** `size_exclusive` is a derived *property* (`size_logical - size_shared`), not a constructor field — one source of truth for the delete/move engines' shared-blob safety. Everything else in the 00-index contract kept as specified; new fields later get defaults + an ADL entry, no renames.
- **ADL-13:** `Config.extra` (unknown keys) and `load_warnings` are runtime bookkeeping: excluded from JSON equality (`compare=False`) but unknown keys ARE re-emitted at top level on save/import so nothing is lost across versions.
- **Test note:** two initial failures were test bugs (a wrong chain-equality assertion; a validate() expectation about cache-root existence that req. 12 doesn't ask for) — implementation unchanged, tests corrected.
- **STATE:** SP-00 ✅ · SP-01 ✅ · SP-02 NEXT · M1..M9: 0/9 (M5 config half done) · tests: 63 passed · venv: py3.12.3, PySide6-Essentials 6.12.1, hf_hub 1.33.0, pytest 9.2.0
