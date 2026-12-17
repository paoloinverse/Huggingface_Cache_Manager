# SP-07 — Worker Infrastructure (Threads, Progress, Cancel)

| Field | Value |
|---|---|
| **Wave** | 3 (Operations) |
| **Milestones** | prerequisite for M6–M8 |
| **Depends on** | SP-06 |
| **Blocks** | SP-08, SP-09 |
| **Status** | ✅ Done (2026-12-17) — see tracking.md LOG |

## Goal
Move all slow work off the GUI thread behind one small, well-tested worker layer: scanning, file operations, and (in SP-09) downloads. Uniform progress + cancel semantics, serialized destructive work, and no Qt object touched from a worker thread.

## Read first
Master plan §2 "Concurrency" row, §4.5. `00-index.md` worker contract.

## Deliverables
| Path | Content |
|---|---|
| `src/hf_analyst/workers.py` | `WorkerSignals`, `ScanWorker`, `OperationWorker`, `TaskRunner`, `Cancelled` exception |
| `tests/test_workers.py` | offscreen tests with `QSignalSpy` |

## Requirements
1. `WorkerSignals(QObject)`: `started()`, `progress(int percent, str message)`, `finished(object result)`, `failed(str message, str traceback)`, `cancelled()`. All cross-thread connections use `Qt.QueuedConnection` (default for auto-connections across threads) — never emit from the GUI thread.
2. `ScanWorker(QRunnable)` — wraps `scanner.scan_cache(cache_root, config)`. Emits `progress(-1, "scanning <root>")` then `finished(CacheScan)` or `failed`. `cancel()` sets a `threading.Event`; scan is fast (<3 s), so cancel is checked before start and after finish only (documented).
3. `OperationWorker(QRunnable)` — generic: `OperationWorker(fn: Callable[[ProgressReporter, CancelToken], T])`. `ProgressReporter` = `(done_bytes: int, total_bytes: int, message: str)` → emits `progress(percent, message)` throttled to ≤ 20 emits/s (time-based, not per-file). `CancelToken.is_cancelled() -> bool`, `CancelToken.raise_if_cancelled()` raising `Cancelled`.
4. `Cancelled(Exception)` — the only exception that produces `cancelled()` instead of `failed()`.
5. `TaskRunner(QObject)` — owns a `QThreadPool` with `maxThreadCount(1)` for operations (destructive work serialized) and a separate pool (max 2) for scans. API: `submit_scan(cache_root, config) -> ScanWorker`, `submit_operation(fn, *, label) -> OperationWorker`, `cancel_current()`, `busy -> bool`, `active_label -> str|None`; re-emits signals as `scanFinished(CacheScan)`, `operationFinished(object)`, `operationFailed(str)`, `operationCancelled()`, `progress(int, str)`. Submitting while an operation is busy raises `RuntimeError("operation in progress")` (UI disables buttons anyway).
6. Workers must not touch any `QWidget`; they may only use `QObject` signals and plain Python data (Path, dataclasses, ints).
7. Keep strong references to active workers/runnables in `TaskRunner` until finished (QRunnable auto-deletion otherwise → crash). Disconnect signals after finish.
8. Exceptions inside `fn` are caught in `OperationWorker.run`, emitted via `failed(message, formatted traceback)`; `logger.exception` also called. Never let a worker exception propagate to Qt.
9. Thread naming for debugging: set `QThread.currentThread().setObjectName("hf-op")` / `"hf-scan"`.
10. `MainWindow` integration: replace `run_scan()` body with `TaskRunner.submit_scan(...)`; connect `progress` → status bar progress bar, `scanFinished` → `apply_scan`, `operationFailed` → error box, `operationCancelled` → status message `"Cancelled"`. While busy: disable action buttons, show progress bar, enable a `Cancel` button in the status bar.
11. Shutdown: `MainWindow.closeEvent` calls `runner.cancel_current()` and `waitForDone(5000)`; if still busy, ask the user to confirm (operation may be mid-copy — SP-08 journal makes it recoverable).

## Acceptance criteria
- [ ] `QT_QPA_PLATFORM=offscreen pytest tests/test_workers.py -q` passes
- [ ] A fake 50-step operation emits `progress` values that are monotonic non-decreasing and end at 100
- [ ] `cancel()` mid-operation → `cancelled()` emitted, `finished` not emitted
- [ ] An operation raising `ValueError` → `failed` emitted with `ValueError` in the message; no crash, no unhandled Qt warning
- [ ] Submitting an operation while one runs raises `RuntimeError`
- [ ] `--self-test` still exits 0 (scan now asynchronous → wait for `scanFinished` before closing)

## Test plan
`test_workers.py`: `test_scan_worker_emits_finished` (on `classic_cache`); `test_operation_progress_throttle` (fake fn with `time.sleep(0.01)` × 50, assert ≤ 25 emits); `test_cancel_token`; `test_failure_signal`; `test_serialized_operations`; `test_runner_cancel_current`; `test_worker_no_widget_access` (grep test: `workers.py` contains no `QWidget`/`QMainWindow` import).

## Out of scope
The actual move/delete/download implementations (SP-08, SP-09) — only the plumbing.

## Risks & notes
- PySide6 `QRunnable` + `QThreadPool` is preferred over `QThread` subclasses: no event loop needed in the worker, and `TaskRunner` can serialize trivially.
- Cancellation is **cooperative**: the operation must check the token between files and after each copy chunk. SP-08 must make a cancelled copy leave the source untouched.
- On this box `QThreadPool.globalInstance()` may already have threads from other tests — always use the runner's private pool.

## Handoff
Append the exact signal names to `tracking.md` (SP-08/SP-09 connect to them).
