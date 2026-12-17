# Subplan Index — Hugging Face Cache Analyst

Source of truth for requirements: `../hugging_face_cache_analyst_master_plan.md` (workspace root).
This folder splits that plan into 11 individually pursuable work packages (SP-00 … SP-10) plus the multi-cache-tree extension (SP-11 … SP-15, added after v0.1.0 testing).

**Status (v0.2 release):** SP-00 … SP-15 all ✅ done — M1 … M13 complete; multi-tree support shipped in v0.2.0. See the `STATE:` lines at the tail of `../tracking.md`.

## How to pursue a subplan

1. Read this file, then the subplan file, then the **tail** of `../tracking.md` (`tail -60 ../tracking.md`) — the last `STATE:` line is the current project state.
2. Check the subplan's **Depends on** rows are ✅ in `../tracking.md`.
3. Implement, run the subplan's acceptance commands, then **append** a log entry to `../tracking.md` (never edit earlier entries).
4. Finish by appending a new entry whose last line is `STATE: ...` (one line, full project state).

## Conventions

- Python 3.12+ (project venv `.venv/`, see SP-00). Source under `src/hf_analyst/`, tests under `tests/`.
- No Qt import outside `hf_analyst.ui.*`, `hf_analyst.workers`, `hf_analyst.main` — scanner/operations/config/models must import headless.
- GUI tests run with `QT_QPA_PLATFORM=offscreen` (no display in this environment).
- All destructive tests use synthetic caches under pytest `tmp_path`. **Never mutate** the live cache at `<workspace>/.cache/huggingface/hub` (121 GB) — read-only reference only.
- The shell tool blocks `rm` and `mount`-like commands; use Python (`shutil`, `Path.unlink`, `shutil.rmtree`) inside code and test teardown, and do file writes with the python tool.
- Filesystem facts come from stdlib only (`os`, `stat`, `pathlib`, `shutil`, `/proc/mounts`). Third-party: `PySide6-Essentials`, `huggingface_hub`.
- Never raise from a scanner code path on permission/IO errors: record the problem on the model/scan (`problems: list[str]`, `warnings: list[str]`).

## Waves and dependency graph

```
Wave 1  SP-00 ──► SP-01 ──► SP-02 ──► SP-03 ──► SP-04
Wave 2                                      └────► SP-05 ──► SP-06
Wave 3                                                 └────► SP-07 ──► SP-08 ──► SP-09
Wave 4                                                                        └────► SP-10
Wave 5  (multi-tree)  SP-11 ──► SP-12
Wave 6                     └────► SP-13 ──► SP-14
Wave 7                                      └────► SP-15
```

| SP | Title | Wave | Milestones | Depends on | Status |
|---|---|---|---|---|---|
| SP-00 | Project scaffolding & test harness | 1 | — | — | ✅ |
| SP-01 | Config & data model | 1 | M5 (config half) | SP-00 | ✅ |
| SP-02 | Cache discovery & mount detection | 1 | M1 | SP-01 | ✅ |
| SP-03 | Symlink tracer & shared-blob reference map | 1 | M2 | SP-02 | ✅ |
| SP-04 | State classifier, quant parser, size accounting | 1 | M3 | SP-03 | ✅ |
| SP-05 | Tree model & delegates | 2 | M4 | SP-04 | ✅ |
| SP-06 | Main window & dialogs | 2 | M5 | SP-05 | ✅ |
| SP-07 | Worker infrastructure | 3 | — | SP-06 | ✅ |
| SP-08 | Move engine (Prune & Move / Move & Symlink) | 3 | M6 | SP-07 | ✅ |
| SP-09 | Delete engine & redownload | 3 | M7, M8 | SP-08 | ✅ |
| SP-10 | Installer, README, end-to-end validation | 4 | M9 | SP-09 | ✅ |
| SP-11 | Multi-root data model, config schema & cache-tree discovery | 5 | M10 | SP-04, SP-10 | ✅ |
| SP-12 | Folder layout scanners & multi-root scan orchestrator | 5 | M10 | SP-11 | ✅ |
| SP-13 | Multi-root tree model, proxy & delegates | 6 | M11 | SP-12 | ✅ |
| SP-14 | Main window multi-tree UI, dynamic tree controls & per-root operations | 6 | M12 | SP-13, SP-08, SP-09 | ✅ |
| SP-15 | CLI, documentation & multi-tree end-to-end validation | 7 | M13 | SP-14 | ✅ |

## Shared contracts (do not change without an ADL entry)

### `models.py` (owned by SP-01)

```python
class CacheState(str, Enum):     COMPLETE, PARTIAL, ABORTED, UNKNOWN
class LinkStatus(str, Enum):     REAL, SYMLINK, CASCADED, BROKEN, LOOP, DENIED
class StorageTier(str, Enum):    HOT, COLD, OTHER, UNKNOWN
class MoveStyle(str, Enum):      SYMLINK, PRUNE

MountInfo(device, mountpoint, fstype, options, read_only)
SymlinkHop(path, raw_target, resolved, exists)
SymlinkChain(start, hops, final_target, final_exists, status, cross_device, error)
   .hop_count -> int ; .label -> "Real file" | "1-hop" | "Cascaded (2-hop)" | "Broken" | "Loop" | "Denied"
BlobRef(path, size, referrers, refcount, shared, is_incomplete, is_hub_blob)
FileEntry(rel_path, snapshot_path, chain, size, quant, is_weight)
ModelEntry(repo_id, org, name, path, real_path, state, size_logical, size_shared,
           size_exclusive, quantizations, primary_quant, snapshots, refs, files, chains,
           storage_tier, mount, external_symlink, read_only, shared_blobs,
           incomplete_files, lock_files, problems)
CacheScan(cache_root, real_root, mount, models, hub_blobs, total_unique_bytes,
          total_logical_bytes, scanned_at, duration_s, warnings, read_only, source)
```

### Function contracts

```python
# scanner.py (SP-02..SP-04)
discover_cache_root(config, env=None) -> tuple[Path, str]        # (path, rule that matched)
read_mounts(path="/proc/mounts") -> MountTable
trace_chain(path) -> SymlinkChain
build_blob_index(cache_root) -> dict[Path, BlobRef]
classify_state(...) -> tuple[CacheState, list[str]]
detect_quants(...) -> tuple[list[str], str]                      # (all, primary)
scan_cache(cache_root, config=None, mounts=None) -> CacheScan     # never raises for IO/permission

# operations.py (SP-08, SP-09)
preflight_move(model, dest_root, style, scan, config) -> MovePlan  # raises MoveBlocked
execute_move(plan, progress=None, cancel=None) -> MoveResult
plan_delete(models, include_target=False) -> DeletePlan
execute_delete(plan, confirmed=False, progress=None) -> DeleteResult
redownload(repo_id, cache_dir, progress=None, cancel=None) -> RedownloadResult

# workers.py (SP-07)
ScanWorker -> signals progress(str), finished(CacheScan), failed(str)
OperationWorker -> signals progress(int, str), finished(object), failed(str), cancelled()

# roots.py / folders.py / multiscan.py (SP-11, SP-12) — multi-tree additions
class RootKind(str, Enum):    HF_CACHE, HF_CACHE_EXTERNAL, UNSLOTH, LMSTUDIO, MODELS_FOLDER
class LayoutKind(str, Enum):  HF_HUB, PUBLISHER_MODEL, FLAT, UNKNOWN

ModelRoot(id, kind, path, label, source, enabled, user_defined, exists, real_path,
          layout, read_only, mount, model_count, total_unique_bytes,
          total_logical_bytes, warnings, problems)     # .display_name, .is_hf_layout
# appended (defaults keep old callers/JSON working):
ModelEntry.root_id, ModelEntry.root_kind, ModelEntry.layout
BlobRef.root_id
CacheScan.roots: list[ModelRoot]

discover_roots(config=None, env=None, *, home=None, mounts=None) -> list[ModelRoot]
detect_layout(path) -> LayoutKind
root_id_for(kind, path) -> str
normalize_root_path(value) -> Path
add_user_roots(roots, specs, *, source="cli", mounts=None, home=None) -> list[ModelRoot]  # SP-15
root_for_model(scan, model) -> ModelRoot | None
models_in_root(scan, root_id) -> list[ModelEntry]
scan_models_folder(root_path, *, root_id="", kind=..., config=None, mounts=None) -> CacheScan
scan_roots(roots=None, *, config=None, mounts=None, progress=None, cancel=None) -> CacheScan
# scan_cache(cache_root, config=None, mounts=None, *, root_id="", root_kind=None) stays single-root
# and fills one ModelRoot entry in scan.roots.
# config.py additions (SP-11): unsloth_models_path, lmstudio_models_path,
# extra_roots: list[dict], auto_roots: bool, disabled_root_ids: list[str]
# main.py (SP-15): --scan-only multi-root JSON; --root KIND:PATH (repeatable, run-only,
# source="cli"); --no-auto-roots; --cache legacy single-root; --self-test logs roots=N;
# MainWindow(config, *, config_path=None, parent=None, run_roots=None) scans run_roots
# instead of discovery (CLI overrides never written to the config file).
```

## Empirical facts about the target cache layout (measured 2026-12-16)

Live cache: `<workspace>/.cache/huggingface/hub`, 121 GB, 4 model dirs, `/dev/nvme1n1p1` (ext4).
It uses the **huggingface_hub 1.x shared-blob layout**, not only the classic one:

- `hub/blobs/<2-hex>/<sha256>` — hub-level master blob store; sidecars `<sha>.refs`, `<sha>.lock`; marker file `hub/blobs/.huggingface-shared-blobs` (content `1`).
- `hub/blobs/<xx>/<sha>.refs` = newline list of `models--<org>--<name>/blobs/<sha>` referrers → authoritative refcount source.
- Per-model `models--*/blobs/<sha>` may be a **symlink** `../../blobs/<xx>/<sha>` → snapshot link becomes a **2-hop cascade**.
- `hub/.locks/<models--...>/<sha>.lock`, `studio-main.lock`, `studio-main.json` — lock bookkeeping outside the model dir.
- `models--*/trees/<commit>.json` — file manifest (size, blob_id, lfs_sha256, xet_hash); `models--*/.transport.*` companion files.
- Cross-model sharing is real: blob `537fac73…` is referenced by two models (`.refs` lists both).
- Classic layout also present: `models--unsloth--bge-small-en-v1.5` has real 40-hex (sha1) blobs in its own `blobs/` dir, 1-hop snapshot links.


## Multi-cache-tree extension (SP-11 … SP-15)

Added 2026-12-17 after v0.1.0 testing: the app must manage **multiple cache trees**, not only the main Hugging Face cache. Each added tree behaves like the main HF tree — collapsible, expandable, scrollable, selectable/checkable for operations — with additional dynamic UI (root chips bar, `+ Add tree`, `Manage trees…` dialog, root context menu).

### Root kinds and detected locations (empirical, 2026-12-17)

| Kind | Auto-detection | Layout |
|---|---|---|
| `hf_cache` (primary) | existing `discover_cache_root()` priority: `config.cache_root_override` → `HF_HUB_CACHE` → `HF_HOME/hub` → `HUGGINGFACE_HUB_CACHE` → `XDG_CACHE_HOME/huggingface/hub` → `~/.cache/huggingface/hub` | HF hub (`models--*` + `blobs/`, classic/shared-blob) |
| `unsloth` (Studio + Desktop) | `config.unsloth_models_path` override; `UNSLOTH_STUDIO_HOME`/`STUDIO_HOME` → `<v>/models`; `UNSLOTH_HOME` → `<v>/studio/models`; default `~/.unsloth/studio/models`; studio HF cache `<studio_root>/cache/huggingface/hub`; best-effort read-only `studio.db` (`hugging_face_cache_home` + model dirs) | models folder (flat or `org/name`) or HF hub |
| `lmstudio` | `config.lmstudio_models_path` override; `~/.lmstudio/settings.json` `downloadsFolder` (utf-8-sig); `~/.lmstudio/models`; legacy `~/.cache/lm-studio/models`; Flatpak `~/.var/app/ai.lmstudio.lm-studio/.lmstudio/models` | `<publisher>/<model>/<files>` (gguf/safetensors/MLX, `model.yaml`) |
| `hf_cache_external` | user-added path; `.../huggingface` normalises to `.../hub` | HF hub (delegates to existing `scan_cache`) |
| `models_folder` | user-added arbitrary folder | `<publisher>/<model>/…` or `<model>/…` |

- **Not auto-scanned**: `~/.lmstudio/hub/models` (LM Studio virtual metadata, not weights).
- **Operations per kind**: Move (both styles) and Delete work for every kind; Redownload only for `HF_HUB` layout roots (folder models have no HF `.incomplete` protocol). Folder-layout Move flattens real files to `<dest>/<org>/<name>/…`; Delete removes only the model dir (unlink-only default for symlinked model dirs).
- **Safety**: `execute_delete` path authorisation stays per-root (the plan's `cache_root` is the group's root); symlinks never followed; folder models have no hub blob/refs/locks logic.
- **UI**: top level of the tree is one `RootNode` per tree (Root → Org → Model → Details), tri-state checks keyed by `(root_id, repo_id)`, root filter chips, `+ Add tree` menu, `RootsDialog`, root context menu; 6-column contract unchanged.
- **JSON/CLI**: `CacheScan.to_json()` gains `roots`; models gain `root_id`/`root_kind`/`layout`; hub blobs gain `root_id`; `cache_root` remains the primary HF root. `--scan-only` scans all roots; `--root KIND:PATH` (repeatable) and `--no-auto-roots` added; `--cache` remains single-root.

### Subplans

- **SP-11** — `SP-11-multi-root-model-config-discovery.md` (Wave 5, M10): enums, `ModelRoot`, appended `ModelEntry`/`BlobRef`/`CacheScan` fields, config schema, `roots.py` discovery/dedupe/validation, `studio.db` + LM Studio settings probes.
- **SP-12** — `SP-12-folder-scanners-multi-root-scan.md` (Wave 5, M10): `folders.py` (folder layout enumeration, files, quants, states, sizes, shared files), `multiscan.py` (`scan_roots`, merge, progress/cancel), single-root `scan_cache` tagging.
- **SP-13** — `SP-13-multi-root-tree-model-delegates.md` (Wave 6, M11): `RootNode` hierarchy, per-root tri-state & key-based check preservation, proxy root filter/search/sort, folder `Files` detail group, kind/RO chips in delegates, per-root stats.
- **SP-14** — `SP-14-mainwindow-multi-root-ui-operations.md` (Wave 6, M12): multi-root worker scan, dynamic tree bar (chips + `+ Add tree` + `Manage trees…`), `RootsDialog`, root context menu, expansion preservation, status/tooltips, root-aware Move/Delete/Redownload/journal recovery, folder operations + `DeleteBatchResult`, per-root read-only gating.
- **SP-15** — `SP-15-cli-docs-multi-root-e2e.md` (Wave 7, M13): `--scan-only` multi-root JSON, `--root`/`--no-auto-roots`, report script + `docs/real-cache-scan.md`, README "Supported cache trees", multi-root slow e2e lifecycle, live read-only checks, performance bounds, v0.2 release checklist.

### Handoff between the extension subplans

- SP-11 exports `discover_roots`, `ModelRoot`, `RootKind`, `LayoutKind`, `root_for_model`, `models_in_root`, `validate_roots`; SP-12 consumes them and never re-implements HF blob logic (delegates to `scan_cache`).
- SP-12 tags every `ModelEntry` with `root_id/root_kind/layout` and every `BlobRef` with `root_id`; `scan.roots` carries per-root counts/totals/mount/RO/warnings.
- SP-13 keys checks by `(root_id, repo_id)`; exposes `checked_models_by_root()`, `root_nodes`, `index_for_root`, `index_for_key`, `set_root_filter`.
- SP-14 passes each root group's `root.path` as `cache_root` to `plan_delete`/`execute_delete`; `preflight_move` resolves the model's root from `scan.roots`; folder moves never create symlinks inside the destination; Redownload filters to `layout is HF_HUB`.
- SP-15 keeps `--cache` and old JSON keys backward compatible; all destructive tests stay on tmp fixtures; live cache is read-only.
