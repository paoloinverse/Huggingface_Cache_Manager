# SP-08 — Move Engine (Prune & Move / Move & Symlink)

| Field | Value |
|---|---|
| **Wave** | 3 (Operations) |
| **Milestones** | M6 |
| **Depends on** | SP-07 (and SP-04 data) |
| **Blocks** | SP-09, SP-10 |
| **Status** | ✅ Done (2026-12-17) — see tracking.md LOG |

## Goal
The most dangerous code in the project: move a model out of the HF cache to Hot/Cold/custom storage **without losing data and without leaving broken links**, in two styles (detach vs. transparent symlink tiering), with pre-flight checks, verification, atomic swap and rollback. Headless, fully unit-tested, wired to the toolbar actions.

## Read first
Master plan §4.4 (both styles, pre-flight, shared blob safety), §8 edge-case matrix. `00-index.md` contracts.

## Deliverables
| Path | Content |
|---|---|
| `src/hf_analyst/operations.py` | section "Move": `MoveBlocked`, `PlannedFile`, `MovePlan`, `MoveResult`, `build_destination_dir()`, `plan_move()`/`preflight_move()`, `execute_move()`, `verify_tree()`, journal read/write |
| `tests/test_move_plan.py`, `tests/test_move_execute.py` | unit tests incl. fault injection |
| `src/hf_analyst/ui/main_window.py` | wire `Move to Hot/Cold/Elsewhere…` → `MoveDialog` → `TaskRunner.submit_operation(execute_move)` → rescan |

## Requirements

### Destination layout (both styles)
1. `build_destination_dir(dest_root, repo_id) -> Path` = `<dest_root>/<org>/<name>` (e.g. `…/unsloth/Qwen4-35B-A3B-GGUF`). Reject `repo_id` containing `..`, absolute parts, or empty org/name (`MoveBlocked`).
2. The destination is a **self-contained, flattened HF model directory**:
   ```
   <dest>/<org>/<name>/
     blobs/<sha256-or-sha1>        real files (materialized; cascades flattened)
     refs/<ref>                    text, copied verbatim (commit hash + \n)
     snapshots/<commit>/<rel>      relative symlinks -> ../../blobs/<sha>   (1 hop, model-local)
     trees/                        copied verbatim if present
     .transport.*                  copied verbatim if present
     .hf-move-journal.json         only while a move is in progress
   ```
   - For a **classic** model (real blobs already in `models--*/blobs/`): copy the blob files and keep the existing snapshot links (they are already `../../blobs/<sha>` 1-hop).
   - For a **shared-blob** model (blobs are symlinks into `hub/blobs/<xx>/`): copy the **resolved real content** into `<dest>/blobs/<sha>` as a real file; rewrite the snapshot link to point at `../../blobs/<sha>` (same text, now a 1-hop to a local file). Result: zero cascades in the destination.
   - `snapshots/<commit>/<nested>/<rel>` links use the correct number of `../` (`../../blobs/…` from depth 1, `../../../blobs/…` from depth 2, …) — compute from `rel_path.parent` depth.
   - Non-weight, non-blob files (e.g. `.gitattributes`, `config.json` blobs) follow the same rule.
   - `refs/*` values that point at a commit with no snapshot dir: keep the ref file but record a warning.
3. `PlannedFile(src: Path, dst: Path, size: int, kind: Literal["blob","ref","tree","meta","link"], sha_kind: Literal["sha256","sha1","none"])`. `MovePlan(repo_id, style, src_model_dir, dest_model_dir, files, total_bytes, free_bytes, is_repoint, target_existing, warnings)`.
4. **Idempotence / re-point:** if `src_model_dir` is a symlink (`external_symlink`) → `is_repoint=True`: no copy; the plan only re-creates the symlink to the new destination and (if the destination differs from the current target) moves the target dir (same FS: `os.replace`; cross FS: copy+verify+delete). If `dest_model_dir` already exists and is non-empty → `MoveBlocked("destination already exists: …")` unless `overwrite=True` (not exposed in UI).

### Pre-flight (no mutation)
5. `preflight_move(model, dest_root, style, scan, config, *, overwrite=False) -> MovePlan` raises `MoveBlocked(reason, code)` with codes: `read_only_source`, `dest_not_writable`, `dest_not_a_directory`, `dest_inside_source`, `source_missing`, `dest_exists`, `insufficient_space`, `no_files`, `same_path`, `unsupported`.
6. Free-space rule: `shutil.disk_usage(dest_root).free >= ceil(total_bytes * 1.05)` **and** the destination filesystem is not the source filesystem when `style == PRUNE`? No — pruning frees source space; rule stays 1.05 for both styles. For `is_repoint` cross-FS the same rule applies to the target move.
7. Destination parent is created (`mkdir(parents=True, exist_ok=True)`) during preflight? **No** — preflight is pure; `execute_move` creates dirs. Preflight checks the nearest existing ancestor for writability (`os.access(W_OK|X_OK)`).
8. `total_bytes` = sum of `size` of files to copy (resolved blob bytes + refs/trees/meta). Snapshot links cost 0.
9. Shared blobs are **never moved out of the hub store**: for `style == PRUNE` the plan lists `shared_blobs_kept: list[Path]` (refcount > 1) which stay in `hub/blobs/`; for `style == SYMLINK` the source cache is not touched at all, so nothing is removed.

### Execute
10. `execute_move(plan, progress=None, cancel=None) -> MoveResult` (`moved_bytes`, `files_copied`, `duration_s`, `warnings`, `dest_model_dir`, `style`). Steps:
    a. Create `dest_model_dir` tree; write journal (`state:"copying"`, plan summary) into `dest_model_dir/.hf-move-journal.json`.
    b. Copy blobs: stream copy in 8 MiB chunks, `progress(done, total, "copying <sha>")`, check `cancel.raise_if_cancelled()` between chunks and files. Preserve mtime (`os.utime` with `ns`) — HF does not require it but it keeps `trees/` consistent. Copy into `<name>.part` then `os.replace` to final name so a crash never leaves a truncated blob under the final name.
    c. Write `refs/*` (verbatim bytes) and copy `trees/`, `.transport.*`.
    d. Create snapshot symlinks (relative, via `os.symlink`).
    e. **Verify**: `verify_tree(plan)` — every planned destination file exists with equal size; symlinks resolve and `hop_count == 1`; `verify="size"` default, `verify="hash"` optional (sha256/sha1 of blob content matches the blob filename when the name is a valid hex digest of that length — for classic 40-hex names sha1, for 64-hex sha256). Mismatch → raise `MoveVerificationError` → rollback.
    f. **Commit** — `style == SYMLINK`: rename `src_model_dir` → `src_model_dir.with_name(name + ".hfmove-old-<ts>")` (atomic, same fs), create temp symlink `models--org--name.hfmove-new -> dest_model_dir` (absolute target) and `os.replace` it onto the original path (atomic), then remove the `.hfmove-old-*` dir. `style == PRUNE`: remove `src_model_dir`; then for each hub blob referenced **only** by this model (`refcount == 1` from SP-03) delete `hub/blobs/<xx>/<sha>` and its sidecars; for shared blobs remove this model's line from the `.refs` sidecar (rewrite atomically) and keep the blob. Also remove `hub/.locks/<models--…>/` entries for this model **only if** no other process lock is present? — simply remove the model's lock directory (it belongs to this model).
    g. Remove journal; write `MoveResult`.
11. **Rollback** on any exception before commit: delete `dest_model_dir` (only the parts created — safe because the destination did not exist before, guaranteed by preflight), leave source untouched, re-raise as `MoveFailed(cause, rolled_back=True)`. On failure **after** the rename in step f: rename `.hfmove-old-*` back, remove the new symlink.
12. Crash recovery: `recover_journal(cache_root, dest_root)` — scan `dest_root` for `.hf-move-journal.json` and `models--*.hfmove-old-*` in the cache; if a journal exists with `state:"copying"` and no corresponding committed state → delete the partial destination; if `.hfmove-old-*` exists next to a symlinked model → delete the old dir. Called at app start (SP-10 hook) and exposed as a function; tests cover it.
13. Cancel semantics: `cancel` raised during copy → rollback as in 11 and propagate `Cancelled` (SP-07 turns it into `cancelled()`). During commit (rename) cancellation is ignored (sub-second).
14. Never follow symlinks when deleting (`shutil.rmtree` on a symlink raises — check `is_symlink()` first; use `os.unlink` for links).
15. Read-only source mount → `MoveBlocked("read_only_source")` from preflight (check via `MountTable.is_read_only(src_model_dir)`); destination read-only → `dest_not_writable`.

### UI wiring
16. Toolbar `Move to Hot/Cold` uses `config.hot_storage_path`/`cold_storage_path` (if unset → open `SettingsDialog` first). `Move Elsewhere…` opens `MoveDialog`. After `operationFinished` → rescan; status bar shows `Moved 3 models, 41.2 GiB in 12.4 s`; failures → `ProblemsDialog`-style error box with the reason.
17. Store `config.last_custom_move_dir` after a custom move; `config.save()`.

## Acceptance criteria
- [ ] `pytest tests/test_move_plan.py tests/test_move_execute.py -q` passes
- [ ] `Move & Symlink` on `shared_blob_cache` model → destination has real blobs, 1-hop links, no `.hf-move-journal.json`, source path is now a symlink to the destination, `scan_cache` still reports the model as `COMPLETE` with tier `COLD` (config points there)
- [ ] `Prune & Move` on a model that shares a blob → shared blob still present in `hub/blobs/xx/`, `.refs` no longer lists the moved model, other model still `COMPLETE`; exclusive blobs removed
- [ ] Injected `OSError` mid-copy → source byte-identical (hash tree), destination removed, `MoveFailed` raised
- [ ] Injected cancel mid-copy → `Cancelled`, source untouched
- [ ] Insufficient space (monkeypatched `shutil.disk_usage`) → `MoveBlocked("insufficient_space")`, nothing created
- [ ] Re-point flow (`external_model_cache` fixture): destination changes, no data copied, symlink updated
- [ ] `recover_journal` cleans a synthetic half-copied destination and a `.hfmove-old-*` dir

## Test plan
`test_move_plan.py`: dest path building & traversal rejection; flattening plan for a 2-hop cascade (assert `PlannedFile.kind=="link"` entries have 1-hop relative targets and blobs are real); `is_repoint`; every `MoveBlocked` code; 5 % margin boundary; `dest_inside_source`; read-only mount.
`test_move_execute.py`: symlink style end-to-end (then `scan_cache` on dest root → COMPLETE); prune style with shared + exclusive blobs; rollback on injected copy error (monkeypatch `shutil.copyfileobj` to raise after N bytes); cancel token; verify hash mismatch → rollback; journal recovery; `os.replace` atomicity simulated by monkeypatching `os.symlink` to fail once; `.transport.*` and `trees/` copied; empty `refs/` tolerated; model with no snapshot files → `no_files` blocked.

## Out of scope
Delete (SP-09), download (SP-09), install (SP-10).

## Risks & notes
- **Shared blobs**: the live cache proves cross-model sharing (blob `537fac73…`). Prune must consult `BlobRef.refcount` and `.refs` sidecars; when in doubt, keep the blob (leak is safe, deletion is not).
- **Cross-device**: destination on USB/NTFS (`ntfs` has no POSIX symlinks). If the destination fstype is `ntfs|vfat|exfat|fuseblk` → symlink-style destination is still fine (the symlink lives on the source ext4, the data on NTFS) but **never** create symlinks *inside* the destination: snapshot links inside the destination would fail on NTFS. For those fstypes, materialize snapshot entries as **hard links** (same fs) or copies; record this in `warnings`. (Minimum: detect fstype and warn/block with `unsupported` — decide in implementation, log an ADL.)
- Two models sharing a blob that are both moved in one operation: process sequentially, recompute refcounts after each model (the second model's plan must be rebuilt after the first commit).
- `Path.resolve()` on the destination can silently follow a symlinked `dest_root` — acceptable, but compare real paths for `dest_inside_source`.
- fsync before rename for the last blob? Optional (`--fsync`); default off for speed, note in README.

## Handoff
Log the chosen NTFS policy, the journal format, and the exact destination layout in `tracking.md`.
