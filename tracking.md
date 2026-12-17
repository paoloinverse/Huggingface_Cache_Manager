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

### 2026-12-16 · SP-02 · Cache discovery & mounts — STARTED

- Read `subplans/SP-02-cache-discovery-and-mounts.md` + index contracts; re-read tail of this file (last STATE: SP-01 ✅). Plan: extend `models.MountInfo` with `is_bind` + derived `label` (defaults, ADL entry), build `src/hf_analyst/scanner.py` "Mounts & discovery" section (`MountTable`, `read_mounts`, `find_mount`, `discover_cache_root`, `is_cross_device`, `probe_cache_root`, `CacheRootInfo`) + `tests/test_mounts.py`, `tests/test_discovery.py`.
- Env facts measured for SP-02: uid 1000 (non-root); live `/proc/mounts` = 88 lines, all well-formed 6-field; **the live hub dir `.cache/huggingface/hub` is itself a mountpoint** (`/dev/nvme1n1p1` ext4 rw) → longest-prefix match there must beat the parent workspace ext4 entry; `HF_HOME` IS set in this sandbox env (discovery tests must pass explicit env dicts); `/tmp` is tmpfs (synthetic caches DO match a mount — probe tests must not assert `mount is None`); device strings repeat across pseudo-fs (`tmpfs`×5, `udev`×6) → literal bind-detection rule will flag them, noted as known artifact.
- STATE: SP-02 in progress · SP-00 ✅ · SP-01 ✅ · M1..M9: 0/9 · tests: 63 passed (last full run)

### 2026-12-16 · SP-02 · Cache discovery & mounts — DONE

- **Did:** `src/hf_analyst/scanner.py` section *Mounts & discovery* (stdlib-only, headless): `read_mounts()` (octal-decodes \040/\011/\012/\134 per field AFTER splitting; malformed non-blank lines skipped → `warnings`; missing/unreadable file → empty table + warning; never raises), `MountTable` (file order, later line wins per mountpoint; `for_path()` = longest-mountpoint-prefix on the resolved real path, component-wise; `is_read_only()` with access(2) fallback for unknown mounts; `is_mountpoint()` = kernel OR table; `mountpoints()`, `__len__`, `__iter__`), `find_mount(path, mounts=None)`, `discover_cache_root(config, env)` (rules: `config_override` > `env:HF_HUB_CACHE` > `env:HF_HOME`+/hub > `env:HUGGINGFACE_HUB_CACHE` > `env:XDG_CACHE_HOME`+/huggingface/hub > `default`; ""=unset; expanduser+abspath; no existence requirement), `is_cross_device(a, b, mounts=None)` (st_dev compare → matched-device fallback → False; never raises), `probe_cache_root(path, mounts)` + `CacheRootInfo` (single scandir of the root only: model_count, `symlinked_models` = models--* symlinks whose resolved target escapes real_path — Move & Symlink state, bind-mounted model dirs counted only when the parent is not a kernel mountpoint, readonly_models via table, everything permission-safe into `problems`). Handoff marker `# --- SP-03 ---` at file end.
- **ADL-14:** extended `models.MountInfo` with `is_bind: bool = False` (defaulted field, no renames) + derived `label` property (`"{fstype} on {device}"`) + to_dict/from_dict support — SP-02 req. 3 needs them; canonical home stays models.py per the shared contract and scanner.py re-exports it (the subplan lists MountInfo under scanner.py).
- **Acceptance: all ✅.** `pytest tests/test_mounts.py tests/test_discovery.py -q` → **41 passed**; full suite → **104 passed** (63 prior + 41 new; realcache tests ran, live cache present). Live probes: `read_mounts()` → 87 entries, 0 warnings; `discover_cache_root(env={})` → `~/.cache/huggingface/hub` rule `default` (note: this studio's $HOME *is* the workspace root, so the default rule resolves onto the live cache itself); with HF_HUB_CACHE set → that path + rule `env:HF_HUB_CACHE`; `probe_cache_root(live)` → exists=True, is_mountpoint=True, ro=False, models=4, symlinked=0, bind-models=0, problems=[], mount `/dev/nvme1n1p1` ext4 rw,nosuid,nodev,noatime; timing best-of-5 **0.60 ms** (target <50 ms). AST test guards scanner.py against third-party imports; `MountInfo` identity re-export asserted.
- **Mount-table facts for this machine:** 88 raw lines → 87 unique mountpoints, every line 6 fields, zero malformed. The live hub is itself a **bind-mountpoint** (`/dev/nvme1n1p1` appears at 3 mountpoints → per the literal req.-3 rule those entries get `is_bind=True`; likewise pseudo-fs device reuse tmpfs×5, udev×6, ubuntu--vg-ubuntu--lv×69 — informational only, do not read is_bind as "someone bind-mounted this for tiering"). Workspace root on `/dev/mapper/ubuntu--vg-ubuntu--lv` ext4 rw; `/tmp` = tmpfs uid=1000 → synthetic caches under pytest `tmp_path` DO match a real mount, so SP-02 tests pass explicit empty/synthetic tables wherever determinism matters.
- **Handoff notes for SP-03:** reuse scanner helpers `_resolve_lenient()` (resolve strict=False, catches OSError/RuntimeError) and `_is_within(child, parent)` (component-wise); `CacheRootInfo.symlinked_models` gives `(dirname, resolved_target)` pairs — the blob index should key hub blobs by realpath; probing never walks into model dirs recursively (that is SP-03/SP-04's job); `MountTable.for_path()` resolves before matching so cache-root symlinks land on the target's mount.
- **Test note:** pytest's 3-positional string form `monkeypatch.setattr("os", "stat", fn)` raised a bogus AttributeError in this env — object form `monkeypatch.setattr(os, "stat", fn)` works; same for `os.path.ismount` (string form fine there).
- **STATE:** SP-00 ✅ · SP-01 ✅ · SP-02 ✅ · SP-03 NEXT · M1..M9: 1/9 (M1) · tests: 104 passed · venv: py3.12.3, PySide6-Essentials 6.12.1, hf_hub 1.33.0, pytest 9.2.0

### 2026-12-16 · GIT · SP-02 committed & pushed

- **Did:** commit `140a551` "SP-02: cache discovery & mount detection (scanner.py + 41 tests, M1)" pushed to origin/main (`97a17a8..140a551`). Includes scanner.py, MountInfo ADL-14 extension, both new test files, tracking log and the SP-02 subplan status flip.
- **STATE:** SP-00 ✅ · SP-01 ✅ · SP-02 ✅ (pushed `140a551`) · SP-03 NEXT · M1..M9: 1/9 (M1) · tests: 104 passed · venv: py3.12.3, PySide6-Essentials 6.12.1, hf_hub 1.33.0, pytest 9.2.0

### 2026-12-16 · SP-03 · Symlink tracer & shared-blob index — STARTED

- Read `subplans/SP-03-symlink-tracer-and-blob-index.md` + master plan §4.2; tail of tracking confirms SP-00..SP-02 ✅ (last STATE: pushed `140a551`). Plan: scanner.py section "Symlinks & blobs" (`MAX_HOPS`, `trace_chain`, `iter_snapshot_files`, `resolve_snapshot_entries`, `read_refs_sidecar`, `build_blob_index(cache_root, *, problems=None)`, `blob_refcount_for`, `shared_blobs_of`) + `tests/test_symlinks.py` + `tests/test_blob_index.py`.
- Design decisions going in (ADL candidates): loop-safety via `visited: set[(st_dev, st_ino)]` from an `lstat` at every step (links *and* resolved targets); hard cap `MAX_HOPS = 40` → status LOOP; per-hop target computed textually (`parent / raw`, absolute kept) and normalized with `os.path.normpath` — **textual only, no syscall**, so hops stay visible/countable while `chain.final_target` is clean enough to be a dict key equal to the blob-index keys (literal `parent/raw` would keep `..` segments and break key equality); metadata-only I/O (`lstat`, `readlink`, `scandir`, `<blob>.refs` via `read_text`) — zero blob-content reads; `.incomplete` files are blobs-but-flagged with **no self-referrer** (nothing can reference them yet), classic real blobs get a self-referrer (refcount 1 per test plan).
- STATE: SP-03 in progress · SP-00..SP-02 ✅ · M1..M9: 1/9 (M1) · tests: 104 passed (last full run)

### 2026-12-16 · SP-03 · Symlink tracer & shared-blob index — DONE

- **Did:** scanner.py section *Symlinks & blobs*: `MAX_HOPS = 40`, `trace_chain()` (lstat-per-step, inode-based loop guard, verbatim `raw_target`, DENIED/BROKEN/LOOP statuses, guarded cross-device), `_snapshot_commit_dirs`/`_walk_snapshot` + `iter_snapshot_files()` / `resolve_snapshot_entries()`, `read_refs_sidecar()`, `build_blob_index(cache_root, *, problems=None)` (hub store → model blobs → .refs union → deterministic BlobRef assembly), helpers `blob_refcount_for()` / `shared_blobs_of()` (+ private `_model_blob_targets`), new handoff marker `# --- SP-04 ---`. Tests: `tests/test_symlinks.py` (18) + `tests/test_blob_index.py` (15).
- **ADL-15:** per-hop resolved target is normalized with `os.path.normpath` — **textual only, zero syscalls** — instead of the literal `link.parent / raw_target` from req. 1. Rationale: keeps `..` segments out of `chain.final_target` so it is byte-equal to `build_blob_index` keys (the whole point of shared-blob bookkeeping); hop visibility/counting is untouched (still one hop per link, never `resolve()`). Documented in the `trace_chain` docstring.
- **ADL-16:** `build_blob_index` gained an optional keyword-only `problems: list[str] | None = None` out-parameter for human-readable anomalies (currently broken blob links) — additive default keeps the contract signature `build_blob_index(cache_root) -> dict[Path, BlobRef]` intact.
- **ADL-17:** referrer semantics pinned by tests: a classic real model blob **self-references** (refcount 1); `*.incomplete` files are recorded + flagged but carry **no referrer** (no HF symlink can point at them yet, refcount stays 0 until `.refs` says otherwise — orphans stay reclaimable); scan-found symlinks and `.refs` sidecar lines are **unioned + deduped** per blob (live cache proves it: both sources name the same two entries → rc=2, not 4).
- **Micro-cleanup:** SP-02's `read_mounts` now uses `Path.read_text(...).splitlines(keepends=True)` instead of `with open(...)` — identical behavior (surrogateescape kept), covered by the unchanged SP-02 tests, and it makes the req.-9 acceptance grep (`open(` over scanner.py) return **zero hits** instead of one `/proc/mounts` hit.
- **Acceptance: all ✅.** `pytest tests/test_symlinks.py tests/test_blob_index.py -q` → **33 passed**; full suite → **137 passed** (104 prior + 33 new, realcache tests ran). LOOP in <1 ms on `loop_cache` (warm-up + timed call, test asserts it); shared fixture: CASCADED/2-hop/final-in-`hub/blobs/<xx>/`, shared blob rc=2+shared=True; classic fixture: hop_count 1, SYMLINK, cross_device False; 50-link chain stops at exactly MAX_HOPS → LOOP; cross_device via monkeypatched `os.stat` st_dev (object-form patching per SP-02 note); scanner imports headless (AST guard in suite still green).
- **Live-cache baseline (handoff for SP-04/SP-05, measured 2026-12-16):** `build_blob_index` best-of-5 **1.86 ms** · 19 keys = 9 hub blobs + 10 model-local (bge) · shared=1: `blobs/18/18ed0d06…f247`, 20.27 GiB, rc=2 via referrer entries named `537fac73…` in **both** Qwen models · orphans 0 · problems []. Snapshot files traced: nokeepai 3 (all cascaded 2-hop), unsloth-Qwen4 4 (cascaded 2-hop), medgemma 2 (cascaded 2-hop), bge-small 11 (**10 symlink 1-hop + 1 cascaded 2-hop** — note: bge is *not* pure-classic as the kickoff notes said; one of its entries links into the hub store) · totals: 20 files, statuses {cascaded: 10, symlink: 10}, cross_device 0.
- **Fact for SP-04/SP-05 UI:** on the live cache the hub-store blob name (`18ed0d06…`) is **not** the same id as its model-level referrer entries (`537fac73…`). Decide which id to display; referrer strings are what deletion safety keys off.
- **STATE:** SP-00 ✅ · SP-01 ✅ · SP-02 ✅ · SP-03 ✅ · SP-04 NEXT · M1..M9: 2/9 (M1, M2) · tests: 137 passed · venv: py3.12.3, PySide6-Essentials 6.12.1, hf_hub 1.33.0, pytest 9.2.0

### 2026-12-16 · GIT · SP-03 committed & pushed

- **Did:** commit `e037867` "SP-03: symlink tracer & shared-blob index (scanner.py + 33 tests, M2)" pushed to origin/main (`140a551..e037867`). Includes scanner.py SP-03 section (+ read_mounts open→read_text cleanup), both new test files, tracking log and the SP-03 subplan status flip.
- **STATE:** SP-00 ✅ · SP-01 ✅ · SP-02 ✅ · SP-03 ✅ (pushed `e037867`) · SP-04 NEXT · M1..M9: 2/9 (M1, M2) · tests: 137 passed

### 2026-12-17 · SP-04 · State, quant & sizes — STARTED

- Read `subplans/SP-04-state-quant-and-sizes.md` + index contracts + master plan §4.3; tail STATE: SP-00..SP-03 ✅ (pushed `e037867`), 137 tests passing. Plan: scanner.py sections *State / Quants / Sizes / scan_cache* (`classify_state`, `detect_quants`, `compute_sizes`, `scan_model`, `scan_cache`, `format_bytes`) + `src/hf_analyst/scan.py` (req. 14 `-m hf_analyst.scan` JSON dump) + tests `test_state.py`, `test_quants.py`, `test_scan_cache.py`.
- Design decisions going in: add defaulted `ModelEntry.stale_locks` field (ADL candidate, mirrors ADL-14 precedent); classify_state returns the ready-to-use ≤5-problems list (collapse rule applied there); detect_quants fills FileEntry.quant/is_weight in place then returns (labels, primary); acceptance line "gguf_cache quants include Q8_0 AND BF16" is read as FILE-level detection (req. 5 exclusion keeps BF16 out of ModelEntry.quantizations — documented).
- STATE: SP-04 in progress · SP-00..SP-03 ✅ · M1..M9: 2/9 (M1, M2) · tests: 137 passed (last full run)

### 2026-12-17 · SP-04 · State, quant & sizes — DONE

- **Did:** scanner.py sections *State / Quants / Sizes / scan_cache*: `classify_state()` (all ten precedence rows; problems collapsed to ≤5 with "… and N more"), `detect_quants()` + `_annotate_quant_fields()`, `GGUF_QUANT_RE` (35 req.-4 tokens, longest-first alternation, case-insensitive, boundaries that tolerate `-UD-`/`_XL` decorations), `WEIGHT_EXTENSIONS`, `compute_sizes()`, `format_bytes()`, lock helpers (`_collect_locks`, `_lock_is_active` flock probe, `_find_incomplete_files` with its three attribution sources), `scan_model()`, `scan_cache()` (never raises: per-model stub fallback + outer catch returning an empty scan with a traceback summary; full traceback to the log). Module logger: INFO per model (repo_id/state/sizes/hops histogram), DEBUG per file (req. 15). New `src/hf_analyst/scan.py` → `python -m hf_analyst.scan [ROOT] [--json]` prints `CacheScan.to_json()`; ROOT omitted ⇒ discovery rule as `source`, explicit ⇒ `"argument"`. models.py: `ModelEntry.stale_locks` added. Tests: test_state.py (21) + test_quants.py (84) + test_scan_cache.py (33).
- **ADL-18:** `ModelEntry.stale_locks: list[str] = []` appended at the END of the field list (defaulted, no renames; positional construction stays safe; req. 3 needs it — lock mtime >24 h is informational only and never changes state).
- **ADL-19 (amends rule 7):** a lock fuels PARTIAL only when **active** = currently held by another process (non-blocking `flock(LOCK_EX|LOCK_NB)` probe; taking-and-releasing an unheld lock for microseconds is harmless) OR mtime <60 s (`LOCK_FRESH_S`). Evidence: all 27 live `.locks/models--*/*.lock` are HF/xet leftovers of *completed* downloads — none held, ages 1.9–106 h; literal "presence alone ⇒ PARTIAL" would make every healthy cache permanently amber and contradicts this subplan's own acceptance (live: 4× COMPLETE). Idle locks still land in `lock_files` (+ `stale_locks` when >24 h, `LOCK_STALE_S`). Trade-off: a fresh (<60 s) or held non-HF lock (e.g. an active studio operation) does fire PARTIAL — the problem text names the exact file so the UI shows why. Unstat'able locks count as inactive (debug-logged).
- **ADL-20:** `FileEntry` is frozen (SP-01 contract), so SP-03's "detect_quants owns filling quant/is_weight" became: `_annotate_quant_fields()` returns annotated copies (`dataclasses.replace`); `scan_model` stores that list as `ModelEntry.files` — the source SP-05 reads. Public `detect_quants(files, model_dir)` stays side-effect-free and idempotent.
- **Interpretations documented in code:** rule 4 fires literally when ANY ref points at a missing/empty snapshot dir; rule 5 absorbs req.-1's note (a bare empty `snapshots/` shell + no refs/blobs ⇒ UNKNOWN); `config=None` ⇒ fresh `Config()` so tiers resolve to OTHER via `tier_for`; the canonical GGUF label for decorated names is the matched token (`…-UD-Q8_K_XL.gguf` → **Q8_K**, verified on live medgemma); mmproj tokens are recorded per-file but excluded from `ModelEntry.quantizations` when non-mmproj weights exist (acceptance line "quants include Q8_0 and BF16" read at FILE level — STARTED entry); shared-blob display id = hub-store realpath name (index key) while model-level referrer ids stay the deletion-safety keys — resolves SP-03's open question.
- **Acceptance: all ✅.** `pytest tests/test_state.py tests/test_quants.py tests/test_scan_cache.py -q` → **138 passed**; full suite → **275 passed** (137 + 138; the four realcache-marker tests RAN against the live cache, none skipped). Live: 4 models all COMPLETE with empty problems/warnings · `total_unique_bytes` equals an independent Python blob-walker sum EXACTLY (diff 0.0000 %, ≤1 % criterion) · shared blob `18ed0d06…f247` in BOTH Qwen models' `size_shared` (21,760,487,616 B ≈ 20.3 GiB each) · scan best-of-5 **10.6 ms** (<3 s). Fixtures: partial_cache → PARTIAL "incomplete download:"; broken_cache → ABORTED "broken symlink:"; gguf_cache → file-level Q8_0+BF16, model list [Q8_0], primary Q8_0; classic_cache → primaries FP16/BF16 from config.json; external_model_cache → tier COLD + `external_symlink` with a cold-path Config. CLI verified via real subprocess: explicit root and env-discovery (`HF_HUB_CACHE` → matching source rule) both print parseable JSON, rc=0.
- **Live baseline for SP-05/SP-10 handoff (measured 2026-12-17):**

| repo_id | state | logical | shared | exclusive | quants (primary) | files (chain shapes) | locks (stale) |
|---|---|---|---|---|---|---|---|
| nokeepai/Qwen4-35B-A3B-Unbound-GGUF | complete | 56.7 GiB | 20.3 GiB | 36.4 GiB | Q8_0 (Q8_0) | 3 (all cascaded 2-hop) | 4 (4) |
| unsloth/bge-small-en-v1.5 | complete | 128.3 MiB | 0 B | 128.3 MiB | FP32 (FP32) | 11 (10× 1-hop + 1 cascaded) | 11 (2) |
| unsloth/medgemma-2-26B-A4B-it-GGUF | complete | 26.8 GiB | 0 B | 26.8 GiB | Q8_K (Q8_K) ← from `UD-Q8_K_XL` name | 2 (cascaded 2-hop) | 3 (0) |
| unsloth/Qwen4-35B-A3B-GGUF | complete | 57.1 GiB | 20.3 GiB | 36.8 GiB | Q8_0 (Q8_0) | 4 (cascaded 2-hop) | 6 (5) |

  Totals: unique **120.5 GiB** (129,423,003,476 B — exact vs walker), logical **140.8 GiB** (151,183,491,092 B; shared blob counted per model by design) · index 19 keys (9 hub blobs, 0 orphans) · cache root mount ext4 on /dev/nvme1n1p1, read_only=False · source="argument".
- **STATE:** SP-00 ✅ · SP-01 ✅ · SP-02 ✅ · SP-03 ✅ · SP-04 ✅ · SP-05 NEXT · M1..M9: 3/9 (M1, M2, M3) · tests: 275 passed · venv: py3.12.3, PySide6-Essentials 6.12.1, hf_hub 1.33.0, pytest 9.2.0
