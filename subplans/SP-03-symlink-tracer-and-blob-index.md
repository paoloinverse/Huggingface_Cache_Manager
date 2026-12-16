# SP-03 — Symlink Tracer & Shared-Blob Reference Map

| Field | Value |
|---|---|
| **Wave** | 1 (Foundation) |
| **Milestones** | M2 |
| **Depends on** | SP-02 |
| **Blocks** | SP-04, SP-08, SP-09 |
| **Status** | ✅ Done (2026-12-16) — see tracking.md LOG |

## Goal
The core pain point of the whole project: resolve **every** file in every snapshot to its real bytes, classify the link chain (real / 1-hop / cascaded 2+ / broken / loop / denied), and build the **hub-level blob index with refcounts** so shared blobs are never destroyed.

## Read first
Master plan §4.2 (tracer), §4.4 "Shared Blob Safety". `00-index.md` → "Empirical facts".

## Deliverables
| Path | Content |
|---|---|
| `src/hf_analyst/scanner.py` | section "Symlinks & blobs": `trace_chain()`, `iter_snapshot_files()`, `build_blob_index()`, `read_refs_sidecar()`, `resolve_snapshot_entries()` |
| `tests/test_symlinks.py`, `tests/test_blob_index.py` | unit tests |

## Requirements

### Chain tracing
1. `trace_chain(path: Path) -> SymlinkChain`. Iterative loop with `visited: set[tuple[int,int]]` of `(st_dev, st_ino)` of each link **and** of each resolved directory step; hard cap `MAX_HOPS = 40`.
   - `os.readlink` raw target kept verbatim in `SymlinkHop.raw_target`; `resolved = (link.parent / raw_target)` for relative targets, `Path(raw_target)` for absolute; **do not** call `.resolve()` per hop (it hides hops).
   - `lstat` each step (not `stat`) so a link is never followed implicitly.
   - Status: 0 hops → `REAL`; 1 → `SYMLINK`; ≥2 → `CASCADED`; final target missing → `BROKEN`; revisit → `LOOP`; `PermissionError` → `DENIED` (message in `.error`).
   - `final_target` = last hop's `resolved` (or `start` for REAL); `final_exists = os.path.exists(final_target)` (guard exceptions).
   - `cross_device = st_dev(start.parent) != st_dev(final_target)` when the target exists; `False` otherwise.
   - Never raises: every `OSError` becomes a status/`error` string.
2. `hop_count` = `len(hops)` (number of links traversed — **not** path depth). A snapshot link `Q8_0/x.gguf -> ../../../blobs/<sha>` that lands on a symlinked model blob is **2 hops**.
3. `iter_snapshot_files(model_dir) -> list[Path]`: walk `snapshots/<commit>/**` yielding every non-directory entry (files and symlinks, including broken ones; `os.scandir` recursion, `follow_symlinks=False`). Include hidden files. Empty/missing `snapshots/` → `[]`.
4. `resolve_snapshot_entries(model_dir) -> list[FileEntry]`: for each snapshot entry, `trace_chain`, size = `st_size` of the final target if it exists else 0; `rel_path` relative to `snapshots/<commit>/`; `is_weight` per extension list in SP-04 (`detect_quants` owns it — leave `quant=None, is_weight=False` for SP-04 to fill).

### Blob index & refcounts
5. `read_refs_sidecar(blob_path) -> list[str]`: read `<blob>.refs` (UTF-8, newline-separated `models--…/blobs/<sha>` lines, ignore blanks/comments); missing/unreadable → `[]`.
6. `build_blob_index(cache_root) -> dict[Path, BlobRef]` keyed by the **real** blob path (after resolving symlinks):
   - Enumerate `hub/blobs/<xx>/<sha>` real files (skip sidecars `*.refs`, `*.lock`, and the `.huggingface-shared-blobs` marker). These are `is_hub_blob=True`.
   - Enumerate every `models--*/blobs/*`: entry may be a real file (classic layout) or a symlink (shared layout) → resolve with `trace_chain`; a broken one is recorded as `BlobRef` with `size=0` + problem, not dropped.
   - `referrers`: list of the model-blob entry paths (unresolved, i.e. `models--…/blobs/<sha>`) that point at this real blob. Build from the directory scan **and** union with `.refs` sidecar content (union, dedupe) so a missing sidecar doesn't undercount.
   - `refcount = len(referrers)`, `shared = refcount > 1`.
   - `is_incomplete = True` for `*.incomplete` files (they are named `<sha>.incomplete` in `blobs/` or the hub store).
   - Blobs present in the hub store with **no** referrers at all → `refcount=0` (`orphan`); record them (they are reclaimable).
7. Sidecars must never be treated as blobs; `.incomplete` files are blobs-but-not-valid (exclude from sizes, flag the model PARTIAL).
8. `blob_refcount_for(model_entry, index) -> int` helper and `shared_blobs_of(model) -> list[Path]`.
9. Performance target: `build_blob_index` on the live cache (≈20 blob entries, 121 GB) < 1 s and **zero bytes read from blob contents** (metadata only: `lstat`, `readlink`, `.refs` text files only).

## Acceptance criteria
- [ ] `pytest tests/test_symlinks.py tests/test_blob_index.py -q` passes
- [ ] On `loop_cache` fixture: `trace_chain` returns status `LOOP` in <1 ms and does not hang
- [ ] On `shared_blob_cache`: snapshot entry → `CASCADED`, `hop_count == 2`, `final_target` inside `hub/blobs/<xx>/`; shared blob has `refcount == 2`, `shared is True`
- [ ] On `classic_cache`: `hop_count == 1`, `status == SYMLINK`, `cross_device is False`
- [ ] On the live cache: 4 models traced, the blob `537fac73…` reported `shared=True refcount=2`; scan duration printed to log
- [ ] `grep -n "open(" src/hf_analyst/scanner.py` shows no reads of blob contents

## Test plan
`test_symlinks.py`: real file; 1-hop; 2-hop cascade; 3-hop chain label; absolute target; relative target with `..`; broken final target; self-loop; two-link loop; `MAX_HOPS` chain of 50 links → `LOOP` (or `DENIED`-free `BROKEN`? assert `status == LOOP`); permission-denied via `monkeypatch` of `os.readlink`; `cross_device` via monkeypatched `os.stat` st_dev; `iter_snapshot_files` on nested `Q8_0/` and hidden files.
`test_blob_index.py`: classic layout (real blobs, refcount 1); shared layout with `.refs`; missing `.refs` → refcount still 1 from scan; orphan hub blob → refcount 0; broken model blob symlink recorded; sidecars/marker excluded; union of scan + `.refs` (a model-blob entry that is a symlink to the hub blob while `.refs` lists only one referrer → refcount 2).

## Out of scope
State/quant classification (SP-04), any modification (SP-08/09).

## Risks & notes
- **Hop counting is by links traversed.** Live example: `snapshots/<commit>/Q8_0/Qwen4…-00001-of-00002.gguf -> 531… -> ../../blobs/ce/ce8e…` is a 2-hop cascade even though the first target string has a `../..` shape.
- The hub blob store has **two-level** layout (`blobs/<xx>/<sha>`); the marker file `.huggingface-shared-blobs` signals that hub-level blobs are the canonical store. Handle both present/absent.
- `.refs` is the HF-side refcount bookkeeping; treat it as advisory and always cross-check with the directory scan.
- Do not use `os.walk(followlinks=True)` anywhere.

## Handoff
Log the measured live-cache numbers (models, chains, shared blob ids) in `tracking.md`; they become the acceptance baseline for SP-04/SP-05.
