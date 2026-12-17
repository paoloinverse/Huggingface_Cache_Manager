# SP-12 — Folder Layout Scanners & Multi-Root Scan Orchestrator

| Field | Value |
|---|---|
| **Wave** | 5 (Multi-tree foundation) |
| **Milestones** | M10 |
| **Depends on** | SP-11 |
| **Blocks** | SP-13, SP-14, SP-15 |
| **Status** | ✅ Done (2026-12-17) — see tracking.md LOG |

## Goal
Scan every tree kind into the **same** `CacheScan`/`ModelEntry` vocabulary so the rest of the app (tree model, dialogs, operations) does not care whether a model lives in an HF hub cache, an Unsloth models folder, an LM Studio library or an arbitrary models directory. Two pieces: a permission-safe folder-layout scanner and a multi-root orchestrator that composes it with the existing HF `scan_cache()`.

## Read first
SP-11 contracts (`ModelRoot`, `RootKind`, `LayoutKind`, `discover_roots`), SP-04 `scanner.py` (`scan_cache`, `trace_chain`, `detect_quants`, `classify_state`, `compute_sizes`, `MountTable`). `00-index.md` "Empirical facts".

## Deliverables
| Path | Content |
|---|---|
| `src/hf_analyst/folders.py` (new) | folder-layout scanner: `scan_models_folder()`, `detect_folder_layout()`, `classify_folder_state()`, `folder_model_dirs()`, `collect_model_files()`, `folder_quants()`, `FOLDER_INCOMPLETE_PATTERNS` |
| `src/hf_analyst/multiscan.py` (new) | `scan_roots()`, `merge_root_scans()`, `root_for_model()` re-export, progress/cancel |
| `src/hf_analyst/scanner.py` | minimal additive hooks: `scan_cache(..., root_id="", root_kind=None)` tags models/hub_blobs and fills a single-entry `scan.roots` (backward compatible defaults) |
| `tests/test_folder_scan.py`, `tests/test_multiscan.py` (new), `tests/conftest.py` | fixtures: `lmstudio_models`, `unsloth_models`, `external_hf_cache`, `generic_models`; tests |

## Requirements

### Folder layout scanning (`folders.py`)
1. `scan_models_folder(root_path, *, root_id="", kind=RootKind.MODELS_FOLDER, config=None, mounts=None, progress=None, cancel=None) -> CacheScan` — **never raises** for IO/permission/parse problems; per-model failure → stub `ModelEntry(state=UNKNOWN, problems=[...])` + warning; returns a `CacheScan` with `cache_root=root`, `real_root`, `mount`, `read_only`, `models`, `hub_blobs=[]`, totals, warnings, `source` from caller. Models sorted by `(repo_id.lower(), str(path))`.
2. **HF-style detection first:** if the root itself contains `models--*` dirs or a `blobs/` dir (same probe as `detect_layout`), delegate to `scanner.scan_cache(root, config=config, mounts=mounts)` and return that scan (tagged with `root_id`/`root_kind`/`layout=HF_HUB`). This makes a `models_folder`/`unsloth`/`lmstudio` root that actually holds a hub cache scan correctly.
3. **Model enumeration** (`folder_model_dirs(root) -> list[tuple[Path, str, str, LayoutKind]]`):
   - Skip hidden entries (name starts with `.`), `models--*` leftovers, and non-directories at the root level.
   - For each direct child dir `a`:
     - If `a` itself contains at least one weight file (`WEIGHT_EXTENSIONS` from `scanner.py`, any depth ≤ 2) or `a/config.json` + weights → **FLAT** model: `(a, org="", name=a.name, repo_id=a.name)`.
     - Else for each direct child dir `b` of `a` (skip hidden): if `b` contains at least one weight file (recursive, bounded depth 8) → **PUBLISHER_MODEL** model: `(b, org=a.name, name=b.name, repo_id=f"{a.name}/{b.name}")`.
     - Directories with no weight files anywhere are not models (e.g. LM Studio metadata, `hub/models` virtual entries, docs) — skipped silently unless they contain `*.incomplete`/`*.part` markers or are unreadable (then recorded as a warning on the root).
   - Never descend beyond 2 levels for enumeration; inside one model dir walk recursively (depth cap 8, visited-realpath set to stop symlink loops, skip hidden files, skip `*.lock`/`.refs` sidecars as files? keep them in `lock_files`, not `files`).
   - Model dir itself may be a symlink: do **not** follow it for enumeration containment; record `external_symlink = is_symlink and target escapes root`; walk the resolved dir for files.
4. **File collection** (`collect_model_files(model_dir) -> tuple[list[FileEntry], list[str]]`):
   - For every regular file and symlink inside the model dir (recursive): `rel_path` = POSIX-style path relative to the model dir; `snapshot_path` = the file path as found; `chain = trace_chain(file)`; `size` = final target size (`0` if broken/denied); `quant` + `is_weight` via `_annotate_quant_fields`-equivalent (reuse `GGUF_QUANT_RE`/`_is_weight_name`); hidden files skipped from `files` but still counted in sizes? **No** — count all regular files in sizes (config/tokenizer included), hidden files excluded from display only.
   - Broken/loop symlink → `chain.status` BROKEN/LOOP + `problems` entry `"broken symlink: <rel>"`; permission error → DENIED + problem; never raise.
   - Hardlinks/symlinks to the same real file inside one model count once in `size_logical` (dedupe by `(st_dev, st_ino)` of the final target).
5. **Quant detection** (`folder_quants(files, model_dir) -> tuple[list[str], str]`):
   - Filename tokens: same canonical GGUF order/regex as `detect_quants` (reuse the constants); mmproj exclusion rule identical.
   - `config.json` at the model dir root (≤ 256 KiB, parse errors tolerated) → transformers label via existing `_transformers_label` (AWQ/GPTQ/BNB/FP8/BF16/FP16/FP32/…); appended after GGUF labels.
   - Optional `model.yaml` at model root (≤ 256 KiB): tolerate any YAML syntax; only look for a simple `quantization:` / `quant:` scalar line and append a normalised label if neither filenames nor config.json produced one. Unreadable/corrupt → ignored.
   - No weight files → `([], "unknown")`; weights but nothing recognised → `(["unknown"], "unknown")`; `primary_quant` = quant of the largest weight file, ties alphabetical, else the config label.
6. **State classification** (`classify_folder_state(model_dir, files, problems, incomplete_files, locks) -> tuple[CacheState, list[str]]`):
   - `FOLDER_INCOMPLETE_PATTERNS = ("*.incomplete", "*.part", "*.partial", "*.download", "*.crdownload", "*.tmp")` — recursive scan; matches go to `incomplete_files` (relative paths).
   - `ABORTED` if: model dir missing/unreadable; zero files; zero weight files (`"no model weights found"`); any BROKEN/LOOP/DENIED chain in `files`; model dir empty.
   - `PARTIAL` if `incomplete_files` non-empty (and not ABORTED); active locks alone do **not** change state (recorded in `lock_files`, `stale_locks` > 24 h informational, same as HF ADL-18).
   - `COMPLETE` if ≥ 1 weight file, no incomplete markers, no broken links.
   - `UNKNOWN` for scan-failure stubs only.
   - `problems` deduped; permission problems become entries, never exceptions.
7. **Sizes & sharing:**
   - `size_logical` = sum of unique real-file sizes reachable from the model's `files` (dedupe hardlinks/symlinks inside the model).
   - Root-level sharing: build a `(st_dev, st_ino) → referrers` map across all models of the root; a file referenced by > 1 model is shared → `size_shared` = sum of such file sizes per model; `size_exclusive = size_logical - size_shared` (same invariant as HF). `shared_blobs` stays empty for folder models (no hub blobs); shared *files* are visible through sizes only.
   - `total_unique_bytes` = sum of unique real-file sizes across all models of the root (files outside models, e.g. stray root files, are not counted); `total_logical_bytes` = sum of `size_logical`.
8. **ModelEntry fields for folder models:** `repo_id/org/name/path/real_path/state/size_logical/size_shared/quantizations/primary_quant/snapshots=[]/refs={}/files/chains/storage_tier=config.tier_for(real_path)/mount/read_only/external_symlink/shared_blobs=[]/incomplete_files/lock_files/problems/stale_locks/root_id/root_kind/layout`. `lock_files` = `*.lock` files under the model dir (and one level up? only model dir); `stale_locks` same 24 h rule. Mount/read-only via `MountTable.is_read_only(real_path)`; `storage_tier` via `config.tier_for()` (missing config → fresh `Config`, tier OTHER).
9. Performance: enumeration does at most one `scandir` per level; file walk uses `os.scandir` with `DirEntry.stat(follow_symlinks=False)`; skip nothing silently that matters; target: 100 model dirs / 1 000 files < 1 s, no reading of file contents except `config.json`/`model.yaml` ≤ 256 KiB. Check `cancel.raise_if_cancelled()` between models and every ~200 files when a token is given.

### Multi-root orchestrator (`multiscan.py`)
10. `scan_roots(roots=None, *, config=None, mounts=None, progress=None, cancel=None) -> CacheScan`:
    - `roots is None` → `discover_roots(config)` (SP-11); accepts a `list[ModelRoot]` (also `(roots, rule)` not needed). `progress(done, total, "scanning <display_name>")` before each root; `cancel.raise_if_cancelled()` between roots and between models inside folder scans; `Cancelled` propagates (worker maps to `cancelled()`).
    - One `MountTable` read once (`read_mounts()` unless passed).
    - Disabled roots (`enabled=False`) appear in `scan.roots` with `model_count=0`, `warnings=["disabled"]`, no scan.
    - Missing root (`exists=False` after re-probe) → root in `scan.roots` with `problems=["root does not exist: <path>"]`, 0 models, warning; never raises.
    - Dispatch per root: `root.layout is HF_HUB` → `scanner.scan_cache(root.path, config=config, mounts=table, root_id=root.id, root_kind=root.kind)`; otherwise → `folders.scan_models_folder(root.path, root_id=root.id, kind=root.kind, config=config, mounts=table, progress=..., cancel=cancel)` (which may itself detect an HF hub layout and delegate).
    - Tag every `ModelEntry` (`root_id`, `root_kind`, `layout`) and every `BlobRef` (`root_id`); copy per-root `mount/read_only/real_path/layout/model_count/total_unique_bytes/total_logical_bytes/warnings/problems` back onto the `ModelRoot`.
    - **Merge:** models concatenated in root order, then sorted by `(root_index, repo_id.lower(), str(path))`; `hub_blobs` concatenated (each with `root_id`); duplicates by `normcase(str(real_path))` kept once (first root wins, later root gets warning `"duplicate model <repo_id> already in <root label>"` and its count adjusted). Nested roots: keep both scans but warn `"overlapping roots"`; totals are the sum of per-root totals (documented; SP-11 warns in UI).
    - `CacheScan` top-level backwards-compatible fields: `cache_root/real_root/mount/read_only/source` = primary root's values (first root with `kind is HF_CACHE`, else first enabled root, else `None`/`""`); `total_unique_bytes` = sum of root totals; `total_logical_bytes` = sum of model logical sizes; `warnings` = root warnings prefixed with root label where useful; `scanned_at`/`duration_s` as before.
    - Never raises on IO/permission; unexpected per-root exception → root `problems` + warning + empty root scan (other roots still scanned).
11. `merge_root_scans(root_scans: list[CacheScan], roots: list[ModelRoot]) -> CacheScan` — pure helper used by `scan_roots` and tests (dedupe/sort/totals/primary selection).
12. **Single-root compatibility (`scanner.scan_cache`):** signature gains optional keyword-only `root_id: str = ""`, `root_kind: RootKind | None = None`; models/blobs get the tags; `scan.roots` is filled with **one** `ModelRoot` (id `root_id` or `root_id_for(HF_CACHE, root)`, kind `root_kind or HF_CACHE`, label, source rule, layout `HF_HUB`, counts/totals/mount/read_only/problems). Existing positional calls `scan_cache(root, config, mounts)` behave exactly as before; existing JSON gains `roots` (tests updated in this SP).
13. `folders.py`/`multiscan.py` import no Qt and no third-party packages (stdlib + `hf_analyst` headless modules only); reuse `scanner` helpers rather than duplicating regexes/constants where possible (private imports acceptable inside the package).

## Acceptance criteria
- [ ] `pytest tests/test_folder_scan.py tests/test_multiscan.py -q` passes
- [ ] `lmstudio_models` fixture: `<publisher>/<model>/*.gguf` + `model.yaml` + `config.json` → `PUBLISHER_MODEL` model with `repo_id="publisher/model"`, weights/quants detected (`Q4_K_M` etc.), `COMPLETE`, sizes equal file bytes; `*.incomplete` → `PARTIAL`; empty/no-weights dir → not a model (or ABORTED stub when unreadable)
- [ ] `unsloth_models` fixture: flat `<model>/…` and `<org>/<name>/…` both discovered; `safetensors` + `config.json` (`bfloat16`) → quant `BF16`; MLX `4bit` config tolerated
- [ ] Generic folder with a symlinked weight to a shared file: `size_shared`/`size_exclusive` split correctly, no double count in `total_unique_bytes`
- [ ] A folder root that is actually an HF hub cache (`models--*` + `blobs/`) is scanned by the HF scanner (states, refcounts, cascades) with `layout=HF_HUB`
- [ ] `scan_roots()` on 5 synthetic roots (HF, Unsloth, LM Studio, external HF, models folder): every model has `root_id/root_kind/layout`; per-root counts/totals on `scan.roots`; `cache_root` = primary HF root; `scan.to_json()`/`from_json()` round-trips; duplicate/nested roots deduped with warnings; missing root keeps a root entry with problem; disabled root skipped
- [ ] Cancel token raises `Cancelled` between roots; progress callback called once per root with `(done, total, "scanning …")`
- [ ] Single-root `scan_cache()` output carries one `roots` entry and tagged models; all pre-existing scanner tests pass after expected JSON updates
- [ ] Live cache read-only: `scan_roots(discover_roots())` returns the real HF root models unchanged (4 models, same totals) with no mutation; no Qt import in new modules

## Test plan
`test_folder_scan.py`: fixture builders; layout detection (flat vs publisher/model vs HF hub delegation); file walk incl. nested shards, hidden files, broken/loop symlinks (fast, no hang), permission error (monkeypatched `scandir`/`stat`); quant detection from filename/config.json/model.yaml (corrupt files tolerated); state matrix (COMPLETE/PARTIAL/ABORTED/UNKNOWN); sizes with hardlinks/symlinks/shared file; external symlink model dir; mount read-only; cancel between models; model stub on exception; JSON round-trip.
`test_multiscan.py`: 5-root fixture scan, tags, ordering, per-root totals, primary selection (no HF root → first root), duplicate/nested dedupe warnings, missing/disabled roots, progress/cancel, per-root exception isolation, single-root `scan_cache` compatibility, JSON round-trip.

## Out of scope
Discovery rules/config (SP-11), tree model/delegates (SP-13), UI/operations (SP-14), CLI/docs (SP-15).

## Risks & notes
- **Model folder ambiguity**: LM Studio `~/.lmstudio/models/<publisher>/<model>` vs flat `<model>` in a generic folder — the 2-level heuristic (weights at depth ≤ 2) must be deterministic; log every skipped dir at DEBUG so false negatives are diagnosable. Never recurse the whole filesystem: only roots the user/config provided.
- **`config.json`/`model.yaml` reads** are the only content reads; keep the 256 KiB cap and swallow parse errors. Never hash or read weights.
- **Shared files across models** in a folder root are rare but possible (hardlinks/symlinks); sizes must not double count; deleting one model must never remove the shared file (delete removes only the model dir; symlinks inside it are unlinked, never followed — SP-14).
- **HF hub delegation**: a studio/lmstudio root that turns out to be an HF cache must use the HF scanner's refcount-safe logic; do not reimplement blob handling in `folders.py`.
- **Cancellation**: scanning is fast; cancel between roots/models is enough (no mid-file polling); worker maps `Cancelled` to `cancelled()`.
- Do not mutate any root; read-only mounts still scan and show states.

## Handoff
Log folder state/size/quant rules, fixture shapes and `scan_roots` JSON example in `tracking.md` (ADL-47). SP-13 reads `ModelEntry.layout`/`root_id`; SP-14 uses `scan_roots()` in the worker and per-root totals.
