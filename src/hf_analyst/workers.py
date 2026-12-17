"""Worker infrastructure (SP-07): threads, progress and cancellation.

All slow work runs off the GUI thread through :class:`TaskRunner`, which owns
two private ``QThreadPool``s — one with a single thread for **operations**
(moves/deletes are destructive and must be serialized) and one with two threads
for **scans**.  Workers are plain :class:`QRunnable` subclasses that never touch
a ``QWidget`` (req. 6); they talk to the main thread exclusively through the
:class:`WorkerSignals` holder created on the submitting thread, with every
cross-thread connection explicitly queued (req. 1).

Signal flow::

    pool thread                      main thread (event loop)
    ------------                     -------------------------
    ScanWorker/OperationWorker.run()  TaskRunner._on_* slots (queued)
      └─ WorkerSignals.progress  ───►   ├─ relay: TaskRunner.progress(int, str)
         .finished / .failed            ├─ relay: scanFinished(CacheScan) etc.
         .cancelled / .started          └─ bookkeeping: drop strong ref (req. 7)
                                            └─ MainWindow slots (direct)

Cancellation is **cooperative**: :meth:`OperationWorker.cancel` sets a
:class:`CancelToken`; the operation function must check it (``raise_if_cancelled``
between files/chunks) — SP-08 builds on exactly this contract.  The only
exception that maps to ``cancelled()`` instead of ``failed()`` is
:class:`Cancelled` (req. 4).
"""
from __future__ import annotations

import logging
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import (
    QRunnable,
    Qt,
    QThread,
    QThreadPool,
    QObject,
    Signal,
)

from .models import Cancelled  # noqa: F401 — re-export (ADL-32)
from .multiscan import scan_roots
from .scanner import scan_cache

logger = logging.getLogger("hf_analyst.workers")

__all__ = [
    "Cancelled",
    "CancelToken",
    "WorkerSignals",
    "ProgressReporter",
    "ScanWorker",
    "OperationWorker",
    "TaskRunner",
    "PROGRESS_MIN_INTERVAL_S",
]

#: req. 3 — progress emits are throttled to at most 20 per second (time-based,
#: not per-file); the first emit of a task always passes, and the terminal 100 %
#: emit is forced regardless of the throttle.
PROGRESS_MIN_INTERVAL_S = 1.0 / 20.0


# --------------------------------------------------------------------------- #
# cancellation primitives (reqs. 3–4)
# --------------------------------------------------------------------------- #
# ADL-32 (SP-08): :class:`Cancelled` itself moved to ``models.py`` so the
# headless move engine can raise the exact class this module's workers catch;
# it is re-imported above and stays part of this module's public surface.


class CancelToken:
    """Thread-safe cooperative-cancellation flag handed to every operation.

    The worker creates one per task on the submitting thread; :meth:`cancel`
    may be called from any thread (it is just a ``threading.Event``).  Operation
    functions poll :meth:`is_cancelled` or — preferred at safe points — call
    :meth:`raise_if_cancelled`, which raises :class:`Cancelled`.
    """

    __slots__ = ("_event",)

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        """Request cancellation; safe to call repeatedly and from any thread."""
        self._event.set()

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self) -> None:
        """Raise :class:`Cancelled` if cancellation was requested (req. 3)."""
        if self._event.is_set():
            raise Cancelled("operation cancelled")


# --------------------------------------------------------------------------- #
# signal holder + progress reporting (reqs. 1, 3)
# --------------------------------------------------------------------------- #
class WorkerSignals(QObject):
    """The one signal bundle every worker owns (req. 1).

    Created on the thread that constructs the worker (the GUI/main thread);
    emitted from pool threads only.  ``progress`` carries an ``int`` percent
    where **-1 means indeterminate** (work in flight, total unknown), and
    ``finished`` carries whatever the operation returned / the scan produced.
    """

    started = Signal()
    progress = Signal(int, str)   # (percent 0..100 or -1 indeterminate, message)
    finished = Signal(object)     # CacheScan for ScanWorker; T for operations
    failed = Signal(str, str)     # ("ExcType: message", formatted traceback)
    cancelled = Signal()


class ProgressReporter:
    """Callable passed to operations as their first argument (req. 3).

    Call it as ``reporter(done_bytes, total_bytes, message)``; percentages are
    clamped monotonic (never decreasing), ``total_bytes <= 0`` yields the
    indeterminate ``-1``, and emits pass at most every
    :data:`PROGRESS_MIN_INTERVAL_S` seconds — except the very first one and the
    forced terminal emit from :meth:`finish`, which always go through.

    Single-task use only: exactly one pool thread calls a given instance, so no
    locking is needed (and none is done).
    """

    def __init__(self, on_progress: Callable[[int, str], None], *, label: str = "") -> None:
        self._on_progress = on_progress          # raw signal emitter (percent, message)
        self._label = label
        self._last_emit_s = float("-inf")        # first emit always passes
        self._max_percent = -2                   # clamp floor: below the -1 sentinel

    def __call__(self, done_bytes: int = -1, total_bytes: int = -1, message: str = "") -> None:
        if total_bytes and total_bytes > 0:
            percent = max(0, min(100, int(100 * done_bytes / total_bytes)))
        else:
            percent = -1                          # indeterminate (req. 3)
        self._emit(percent, message)

    def finish(self, message: str | None = None) -> None:
        """Force the terminal ``progress(100, …)`` emit before ``finished()``.

        Guarantees the acceptance property *monotonic non-decreasing, ends at
        100* even for operations that reported nothing (indeterminate tasks).
        """
        text = message if message is not None else (f"{self._label} done" if self._label else "")
        self._emit(100, text, force=True)

    # -- internals ---------------------------------------------------------- #
    def _emit(self, percent: int, message: str, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_emit_s < PROGRESS_MIN_INTERVAL_S:
            return                                # throttled (≤20 emits/s)
        percent = max(percent, self._max_percent)  # monotonic clamp
        self._max_percent = percent
        self._last_emit_s = now
        self._on_progress(percent, message)


# --------------------------------------------------------------------------- #
# failure plumbing (req. 8)
# --------------------------------------------------------------------------- #
def _emit_failure(signals: WorkerSignals, exc: BaseException) -> None:
    """Log with traceback and emit ``failed(message, traceback)`` — never raise.

    The message leads with the exception class name so UI/tests can identify
    the error type (acceptance: "``ValueError`` in the message").
    """
    logger.exception("worker task failed")  # inside `except` scope on purpose
    message = f"{type(exc).__name__}: {exc}"
    try:
        signals.failed.emit(message, traceback.format_exc())
    except RuntimeError:  # pragma: no cover - signals object being torn down
        logger.debug("could not emit failed() (worker signals invalid)", exc_info=True)


# --------------------------------------------------------------------------- #
# workers (reqs. 2, 3, 8, 9)
# --------------------------------------------------------------------------- #
class _BaseWorker(QRunnable):
    """Shared plumbing: signal holder, cancel token, auto-delete veto.

    ``autoDelete`` is overridden to ``False`` and :class:`TaskRunner` keeps a
    strong reference until the terminal signal has been processed (req. 7), so
    the Python wrapper can never be deleted underneath us or garbage-collected
    before the pool picks it up.
    """

    def __init__(self, *, thread_name: str) -> None:
        super().__init__()
        self.signals = WorkerSignals()   # created on the submitting (main) thread
        self._token = CancelToken()
        self._thread_name = thread_name
        #: human-readable task description (shown in UI / runner.active_label)
        self.label: str = ""
        #: result payload after a successful run (convenience; None until then)
        self.result: Any = None

    def autoDelete(self) -> bool:  # noqa: N802 - Qt virtual spelling
        return False

    def cancel(self) -> None:
        """Request cooperative cancellation (thread-safe)."""
        self._token.cancel()

    @property
    def cancel_token(self) -> CancelToken:
        return self._token

    def run(self) -> None:  # pragma: no cover - overridden below
        raise NotImplementedError

    # -- helpers for subclasses --------------------------------------------- #
    def _name_thread(self) -> None:
        QThread.currentThread().setObjectName(self._thread_name)  # req. 9


class ScanWorker(_BaseWorker):
    """Runs a cache scan off the GUI thread (req. 2; SP-14 multi-root mode).

    Two modes:

    * ``cache_root is not None`` — the legacy single-root path: exactly
      :func:`scanner.scan_cache` for that root (``--cache``/tests);
    * ``cache_root is None`` — multi-root: :func:`multiscan.scan_roots` over
      ``roots`` (or discovery when ``roots is None``) with per-root progress
      mapped to percent (``int(done/total*100)``, ``-1`` when total unknown)
      and cancellation checked before/between roots and after the scan.

    Emits exactly one terminal signal: ``finished(CacheScan)``, ``failed(...)``
    or ``cancelled()``.  A scan cancelled mid-flight drops its result and emits
    ``cancelled()``.
    """

    def __init__(
        self,
        cache_root: Path | str | None = None,
        config: Any = None,
        *,
        roots: Any = None,
    ) -> None:
        super().__init__(thread_name="hf-scan")
        self.cache_root = Path(cache_root) if cache_root is not None else None
        self.config = config
        self.roots = list(roots) if roots is not None else None
        if self.cache_root is not None:
            self.label = f"scanning {self.cache_root}"
        else:
            self.label = "scanning cache trees"

    def _on_root_progress(self, done: int, total: int, message: str) -> None:
        """Map ``progress(done, total, msg)`` to a percent emit (SP-14 req. 15)."""
        try:
            total_i = int(total or 0)
            done_i = int(done or 0)
        except (TypeError, ValueError):
            total_i, done_i = 0, 0
        percent = max(0, min(100, int(100 * done_i / total_i))) if total_i > 0 else -1
        self.signals.progress.emit(percent, message)

    def run(self) -> None:
        self._name_thread()
        self.signals.started.emit()
        if self._token.is_cancelled():        # cancel check 1/3: before start
            self.signals.cancelled.emit()
            return
        try:
            if self.cache_root is not None:
                self.signals.progress.emit(-1, f"scanning {self.cache_root}")
                scan = scan_cache(self.cache_root, self.config)
            else:
                scan = scan_roots(
                    self.roots,
                    config=self.config,
                    progress=self._on_root_progress,
                    cancel=self._token,
                )
        except Cancelled:                     # cancel check 2/3: between roots
            logger.debug("scan cancelled mid-flight")
            self.signals.cancelled.emit()
            return
        except Exception as exc:              # req. 8 — never propagate to Qt
            _emit_failure(self.signals, exc)
            return
        if self._token.is_cancelled():        # cancel check 3/3: after finish
            logger.debug("scan finished but was cancelled; result dropped")
            self.signals.cancelled.emit()
            return
        self.result = scan
        self.signals.finished.emit(scan)


class OperationWorker(_BaseWorker):
    """Runs an arbitrary ``fn(reporter, token) -> T`` off the GUI thread (req. 3).

    Terminal-signal contract: exactly one of ``finished(result)``,
    ``failed(message, traceback)`` or ``cancelled()`` is emitted per run.
    ``Cancelled`` raised anywhere inside ``fn`` maps to ``cancelled()`` (req. 4);
    any other exception is logged (:func:`logger.exception`) and surfaced via
    ``failed`` with the formatted traceback — Qt never sees it (req. 8).  On
    success a forced ``progress(100, …)`` precedes ``finished``.
    """

    def __init__(self, fn: Callable[[ProgressReporter, CancelToken], Any], *,
                 label: str = "operation") -> None:
        super().__init__(thread_name="hf-op")
        if not callable(fn):
            raise TypeError("OperationWorker expects a callable fn(reporter, token)")
        self._fn = fn
        self.label = label or "operation"
        self._reporter = ProgressReporter(self.signals.progress.emit, label=self.label)

    def run(self) -> None:
        self._name_thread()
        self.signals.started.emit()
        if self._token.is_cancelled():
            self.signals.cancelled.emit()
            return
        try:
            result = self._fn(self._reporter, self._token)
        except Cancelled:
            logger.info("%s cancelled", self.label)
            self.signals.cancelled.emit()
            return
        except Exception as exc:              # req. 8 — never propagate to Qt
            _emit_failure(self.signals, exc)
            return
        self.result = result
        self._reporter.finish()               # forced terminal 100 % emit
        self.signals.finished.emit(result)


# --------------------------------------------------------------------------- #
# TaskRunner (reqs. 5, 7)
# --------------------------------------------------------------------------- #
class TaskRunner(QObject):
    """Owns the worker pools and re-emits worker signals for the UI (req. 5).

    * ``_op_pool``: **maxThreadCount(1)** — destructive operations are strictly
      serialized; :meth:`submit_operation` raises ``RuntimeError("operation in
      progress")`` while one is active.
    * ``_scan_pool``: maxThreadCount(2) for scans (cheap, read-only).

    Strong references to active workers are kept until their terminal signal has
    been processed, then the worker's connections are disconnected and the
    reference dropped (req. 7).  Re-emitted signals:
    ``scanFinished(object /* CacheScan */)``, ``scanFailed(str)``,
    ``scanCancelled()``, ``operationFinished(object)``, ``operationFailed(str)``
    (message only — the traceback was logged in the worker), ``operationCancelled()``
    and ``progress(int, str)``.

    Additive beyond the required list: ``scanFailed`` / ``scanCancelled`` give
    the UI an honest terminal signal for *scans* too — without them a failed or
    cancelled scan would strand the busy state (the index contract lists only
    the operation terminals).  Recorded as ADL in tracking.md.
    """

    progress = Signal(int, str)
    scanFinished = Signal(object)     # payload: CacheScan
    scanFailed = Signal(str)
    scanCancelled = Signal()
    operationFinished = Signal(object)
    operationFailed = Signal(str)
    operationCancelled = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._op_pool = QThreadPool(self)
        self._op_pool.setMaxThreadCount(1)          # req. 5 — serialized ops
        self._scan_pool = QThreadPool(self)
        self._scan_pool.setMaxThreadCount(2)
        self._active_op: OperationWorker | None = None
        self._active_scans: list[ScanWorker] = []
        #: id(worker.signals) -> worker, for sender()-based terminal handlers
        self._owners: dict[int, _BaseWorker] = {}

    # -- submission ---------------------------------------------------------- #
    def submit_scan(
        self,
        cache_root: Path | str | None = None,
        config: Any = None,
        *,
        roots: Any = None,
    ) -> ScanWorker:
        """Queue a scan on the scan pool; returns the worker.

        ``cache_root=None`` means multi-root mode: ``roots`` (or discovery via
        ``config``) through :func:`multiscan.scan_roots`.  An explicit
        ``cache_root`` keeps the legacy single-root :func:`scanner.scan_cache`
        path (``--cache``/tests).
        """
        worker = ScanWorker(cache_root, config, roots=roots)
        self._track(worker, self._scan_pool)
        return worker

    def submit_operation(self, fn: Callable[[ProgressReporter, CancelToken], Any], *,
                         label: str = "operation") -> OperationWorker:
        """Queue an operation on the single-threaded op pool; returns the worker.

        Raises ``RuntimeError("operation in progress")`` while another operation
        is active (the UI disables action buttons anyway — this guard covers
        programmatic callers, req. 5).
        """
        if self._active_op is not None:
            raise RuntimeError("operation in progress")
        worker = OperationWorker(fn, label=label)
        self._track(worker, self._op_pool)
        return worker

    # -- state --------------------------------------------------------------- #
    @property
    def busy(self) -> bool:
        """True while any operation or scan is still running (req. 5)."""
        return self._active_op is not None or bool(self._active_scans)

    @property
    def active_label(self) -> str | None:
        """Label of the current operation, else of an active scan, else ``None``."""
        if self._active_op is not None:
            return self._active_op.label
        if self._active_scans:
            return self._active_scans[-1].label
        return None

    def cancel_current(self) -> None:
        """Cooperatively cancel whatever is running: the active operation (if any)
        and every in-flight scan.

        Operations only *request* cancellation — a well-behaved ``fn`` notices
        via its :class:`CancelToken` at its next safe point; scans honour it per
        :class:`ScanWorker`'s documented two-check policy.
        """
        if self._active_op is not None:
            self._active_op.cancel()
        for worker in list(self._active_scans):
            worker.cancel()

    def wait(self, timeout_ms: int = 5000) -> bool:
        """Block until both pools are idle or ``timeout_ms`` elapses (req. 11).

        Returns ``True`` when no task was left running (shared deadline across
        both pools).  Used by ``MainWindow.closeEvent``.
        """
        deadline = time.monotonic() + max(0, timeout_ms) / 1000.0

        def _remaining_ms() -> int:
            return max(0, int((deadline - time.monotonic()) * 1000))

        ok_op = self._op_pool.waitForDone(_remaining_ms())
        ok_scan = self._scan_pool.waitForDone(_remaining_ms())
        return bool(ok_op and ok_scan)

    # -- bookkeeping (req. 7) -------------------------------------------------
    def _track(self, worker: _BaseWorker, pool: QThreadPool) -> None:
        """Connect queued signals, keep a strong ref, then start the runnable."""
        self._owners[id(worker.signals)] = worker
        if isinstance(worker, ScanWorker):
            self._active_scans.append(worker)
        else:
            self._active_op = worker  # only one op at a time (guard in submit_*)
        s = worker.signals
        queued = Qt.ConnectionType.QueuedConnection   # req. 1 — explicit cross-thread
        s.progress.connect(self._on_progress, queued)
        if isinstance(worker, ScanWorker):
            s.finished.connect(self._on_scan_finished, queued)
            s.failed.connect(self._on_scan_failed, queued)
            s.cancelled.connect(self._on_scan_cancelled, queued)
        else:
            s.finished.connect(self._on_operation_finished, queued)
            s.failed.connect(self._on_operation_failed, queued)
            s.cancelled.connect(self._on_operation_cancelled, queued)
        pool.start(worker)   # runner + _owners hold strong refs until terminal

    def _release(self, signals: WorkerSignals) -> None:
        """Drop the worker reference and disconnect its signals (req. 7)."""
        worker = self._owners.pop(id(signals), None)
        if worker is None:                      # pragma: no cover - defensive
            return
        pairs = [(signals.progress, self._on_progress)]
        if isinstance(worker, ScanWorker):
            pairs += [
                (signals.finished, self._on_scan_finished),
                (signals.failed, self._on_scan_failed),
                (signals.cancelled, self._on_scan_cancelled),
            ]
        else:
            pairs += [
                (signals.finished, self._on_operation_finished),
                (signals.failed, self._on_operation_failed),
                (signals.cancelled, self._on_operation_cancelled),
            ]
        for sig, slot in pairs:
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):   # not connected / already gone
                pass
        if isinstance(worker, ScanWorker):
            try:
                self._active_scans.remove(worker)
            except ValueError:                  # pragma: no cover - defensive
                pass
        elif self._active_op is worker:
            self._active_op = None

    # -- queued relay slots (run on the main thread) ---------------------------
    def _on_progress(self, percent: int, message: str) -> None:
        self.progress.emit(percent, message)

    def _on_scan_finished(self, scan: Any) -> None:
        signals = self.sender()
        if signals is not None:
            self._release(signals)
        self.scanFinished.emit(scan)

    def _on_scan_failed(self, message: str, tb: str) -> None:
        signals = self.sender()
        if signals is not None:
            self._release(signals)
        logger.error("scan worker failed: %s\n%s", message, tb)
        self.scanFailed.emit(message)

    def _on_scan_cancelled(self) -> None:
        signals = self.sender()
        if signals is not None:
            self._release(signals)
        self.scanCancelled.emit()

    def _on_operation_finished(self, result: Any) -> None:
        signals = self.sender()
        if signals is not None:
            self._release(signals)
        self.operationFinished.emit(result)

    def _on_operation_failed(self, message: str, tb: str) -> None:
        signals = self.sender()
        if signals is not None:
            self._release(signals)
        logger.error("operation failed: %s\n%s", message, tb)
        self.operationFailed.emit(message)

    def _on_operation_cancelled(self) -> None:
        signals = self.sender()
        if signals is not None:
            self._release(signals)
        self.operationCancelled.emit()
