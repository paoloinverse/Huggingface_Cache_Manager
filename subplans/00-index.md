# Subplan Index — Hugging Face Cache Analyst

Source of truth for requirements: `../hugging_face_cache_analyst_master_plan.md` (workspace root).
This folder splits that plan into 11 individually pursuable work packages (SP-00 … SP-10).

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
```

| SP | Title | Wave | Milestones | Depends on |
|---|---|---|---|---|
| SP-00 | Project scaffolding & test harness | 1 | — | — |
| SP-01 | Config & data model | 1 | M5 (config half) | SP-00 |
| SP-02 | Cache discovery & mount detection | 1 | M1 | SP-01 |
| SP-03 | Symlink tracer & shared-blob reference map | 1 | M2 | SP-02 |
| SP-04 | State classifier, quant parser, size accounting | 1 | M3 | SP-03 |
| SP-05 | Tree model & delegates | 2 | M4 | SP-04 |
| SP-06 | Main window & dialogs | 2 | M5 | SP-05 |
| SP-07 | Worker infrastructure | 3 | — | SP-06 |
| SP-08 | Move engine (Prune & Move / Move & Symlink) | 3 | M6 | SP-07 |
| SP-09 | Delete engine & redownload | 3 | M7, M8 | SP-08 |
| SP-10 | Installer, README, end-to-end validation | 4 | M9 | SP-09 |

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
