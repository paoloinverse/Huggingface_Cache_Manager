# SP-09 — Delete Engine & Redownload

| Field | Value |
|---|---|
| **Wave** | 3 (Operations) |
| **Milestones** | M7, M8 |
| **Depends on** | SP-08 |
| **Blocks** | SP-10 |
| **Status** | ✅ Done (2026-12-17) — see tracking.md LOG |

## Goal
Two remaining operations: **permanent, symlink-aware, refcount-safe deletion** with a double confirmation gate, and **resuming incomplete downloads** through `huggingface_hub`.

## Read first
Master plan §4.5. `00-index.md` contracts. SP-06 `DeleteDialog`, SP-07 `OperationWorker`, SP-03 `BlobRef`.

## Deliverables
| Path | Content |
|---|---|
| `src/hf_analyst/operations.py` | section "Delete" + "Redownload": `DeleteEntry`, `DeletePlan`, `DeleteResult`, `plan_delete()`, `execute_delete()`, `redownload()`, `RedownloadResult` |
| `tests/test_delete.py`, `tests/test_redownload.py` | unit tests (download mocked — no network in tests) |
| `src/hf_analyst/ui/main_window.py` | wire `Delete Selected` → `DeleteDialog` → `plan_delete` → `execute_delete`; `Redownload Incomplete` → `TaskRunner` → `redownload` per model |

## Requirements

### Delete plan
1. `plan_delete(models: Sequence[ModelEntry], include_target: bool = False) -> DeletePlan`:
   - `DeleteEntry(model, action: Literal["unlink_only","unlink_and_target","delete_dir"], target: Path|None, bytes_freed: int)`.
   - Non-symlinked model → `delete_dir`, `bytes_freed = size_exclusive + (shared blobs that become orphans)` — compute orphans: for each `BlobRef` with `refcount == number of models in this plan that reference it` → freed once. Shared blobs still referenced by an unselected model are **kept**.
   - `external_symlink` model → `unlink_only` (default) frees only the symlink (0 bytes of data); `unlink_and_target` also deletes the target dir and frees `size_logical` + orphans.
   - Also lists: `locks_to_remove` (`hub/.locks/<models--…>/`), `refs_to_rewrite` (`.refs` sidecars losing this referrer).
   - `bytes_freed` totals, `warnings`.
2. `plan_delete` is pure (reads the `ModelEntry`/`BlobRef` data from the scan, does at most `lstat`); it must **not** delete anything.

### Execute delete
3. `execute_delete(plan, confirmed=False, progress=None) -> DeleteResult` — raises `DeleteNotConfirmed` if `confirmed` is not True (hard gate; the UI passes `True` only after the dialog's two-step confirmation).
4. Deletion safety rules:
   - Refuse to delete a path that is not under the cache root or a recorded `unlink_and_target` target (guard against a stale/hand-edited plan) → `DeleteBlocked`.
   - For `unlink_only`: `os.unlink(model.path)` only; the target dir is untouched.
   - For `delete_dir`: `shutil.rmtree(model.path)`; if `model.path` is a symlink → unlink only (never follow).
   - Delete the orphan hub blobs (`hub/blobs/<xx>/<sha>` + `.refs` + `.lock`) and the now-empty `<xx>` dirs.
   - Rewrite surviving `.refs` sidecars atomically (tmp + `os.replace`) removing the deleted model's lines; if a `.refs` file becomes empty, delete it **only if** the blob itself is gone.
   - Remove `hub/.locks/<models--…>/` for deleted models; leave all other lock dirs (e.g. another tool's) alone.
   - Never touch `.huggingface-shared-blobs`, `CACHEDIR.TAG`, or files outside the cache root.
   - Read-only mount → `DeleteBlocked("read_only")`.
5. `DeleteResult(deleted_models, freed_bytes, removed_blobs, kept_shared_blobs, warnings, errors)` — partial failures are collected, not raised; progress per model.
6. Idempotent: a model already gone → warning, not error.

### Redownload
7. `redownload(repo_id: str, cache_dir: Path, *, revision: str = "main", progress=None, cancel=None) -> RedownloadResult` (`repo_id`, `downloaded_bytes`, `resumed: bool`, `duration_s`, `error: str|None`).
   - Validates `repo_id` with `huggingface_hub.utils.validate_repo_id` (raise `ValueError`).
   - Calls `huggingface_hub.snapshot_download(repo_id=…, cache_dir=str(cache_dir), revision=revision, …)` — **first check the installed 1.33 signature** (`inspect.signature(snapshot_download)`) and pass only supported kwargs (`resume_download` was removed/deprecated in 1.x; do not pass it blindly). Log the chosen kwargs as an ADL entry.
   - Progress: `snapshot_download` accepts a `tqdm_class` — pass a minimal subclass whose `update()` forwards bytes to the `ProgressReporter` and whose `__iter__`/`display` are no-ops; if that proves brittle, fall back to before/after `disk_usage` delta and emit a single 100 % message (documented).
   - Cancel: cannot abort an in-flight `snapshot_download` call cleanly — check the token before starting and after finishing; document that a download in progress runs to completion (its files stay `.incomplete` if interrupted by process exit, which is recoverable).
   - Offline/network errors → `RedownloadResult(error="…")`, never raise out of the worker.
   - `HF_TOKEN`/`hf auth login` are respected automatically by `huggingface_hub`; never log tokens.
8. `MainWindow`: `Redownload Incomplete` → for each checked PARTIAL/ABORTED model → `TaskRunner.submit_operation` chaining `redownload` calls → rescan → status message. After a redownload the model must come back as `COMPLETE` (or still PARTIAL with the new `.incomplete` set).

## Acceptance criteria
- [ ] `pytest tests/test_delete.py tests/test_redownload.py -q` passes
- [ ] `execute_delete(plan)` without `confirmed=True` raises `DeleteNotConfirmed` and deletes nothing
- [ ] Deleting one of two models sharing a blob: shared blob kept, other model still `COMPLETE`, `.refs` now lists only the survivor; exclusive blobs removed; `freed_bytes` equals the sum of removed blob sizes
- [ ] `external_model_cache` fixture: `unlink_only` removes the symlink and leaves the target dir intact; `unlink_and_target` removes both
- [ ] `plan_delete` on the live cache (read-only call, no execution) reports sane `bytes_freed` for one model
- [ ] `redownload` with `snapshot_download` monkeypatched: called once with the expected kwargs; `RedownloadResult.error` set when the mock raises `ConnectionError`

## Test plan
`test_delete.py`: plan for normal model; plan for shared-blob model (two models, delete one → kept blob; delete both → orphan removed); external symlink both actions; orphan hub blobs (`refcount==0`) GC; read-only mount blocked; path-outside-cache guard; partial failure collected; `.locks` cleanup; idempotent second delete; `confirmed` gate.
`test_redownload.py`: `validate_repo_id` rejection; kwargs check against `inspect.signature`; success path with mocked download writing files into a tmp cache → then `scan_cache` shows the model; error path; cancel-before-start.

## Out of scope
Re-downloading the whole cache, remote repo browsing, authentication UI.

## Risks & notes
- `huggingface_hub` 1.33 is installed in the studio env — verify API names against **that** version, not docs for 0.x.
- A delete of a symlinked model whose target is on a read-only or disconnected drive: `unlink_only` must still work (unlink only needs the cache dir writable). Test with a dangling symlink target.
- No `send2trash` by default (plan says permanent delete); optional dependency may be added later behind a config flag — out of scope.

## Handoff
Record the `snapshot_download` kwargs used, and the delete safety rules, in `tracking.md`.
