"""SP-07 acceptance tests — worker infrastructure (offscreen).

Covers the subplan test plan:

* ``test_scan_worker_emits_finished``      (on ``classic_cache``, via TaskRunner)
* ``test_operation_progress_throttle``     (50 × sleep(0.01) steps ⇒ ≤25 emits,
  monotonic, ends at 100 — both acceptance bullets in one)
* ``test_cancel_token``                    (unit + worker.cancel wiring)
* ``test_failure_signal``                  (ValueError → failed("ValueError: …", tb),
  no crash, no critical Qt messages, logger.exception fired)
* ``test_serialized_operations``           (pool sizes 1/2, RuntimeError guard,
  true single-thread execution, label + busy lifecycle)
* ``test_runner_cancel_current``           (+ scan cancel mid-flight drops result)
* ``test_worker_no_widget_access``         (grep + AST: no QWidget/QMainWindow)

plus the SP-07-specific extras: progress-reporter unit behaviour (throttle,
monotonic clamp, forced terminal 100, indeterminate −1), scan cancel-before-start,
terminal-signal bookkeeping/disconnect (req. 7) and worker thread names (req. 9).

Note on event pumping: cross-thread *queued* signals are only delivered while
the main thread pumps its event loop — ``QSignalSpy.wait()`` does not pump, so
every wait here goes through :func:`_pump` (this matches what pytest-qt's
``qtbot.waitUntil`` does internally).
"""
from __future__ import annotations

import ast
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QThread, QtMsgType, qInstallMessageHandler
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication

import hf_analyst.workers as workers_mod
from hf_analyst.config import Config
from hf_analyst.models import CacheScan
from hf_analyst.workers import (
    PROGRESS_MIN_INTERVAL_S,
    Cancelled,
    CancelToken,
    OperationWorker,
    ProgressReporter,
    ScanWorker,
    TaskRunner,
    WorkerSignals,
)


def _pump(app, predicate, timeout_s: float = 10.0) -> bool:
    """Run the event loop until ``predicate()`` holds or the deadline passes."""
    deadline = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.002)
    return bool(predicate())


def _args(spy: QSignalSpy) -> list[list]:
    """QSignalSpy contents as a plain list of argument lists (no iteration in Qt)."""
    return [list(spy.at(i)) for i in range(spy.count())]


# --------------------------------------------------------------------------- #
# req. 2 — ScanWorker on the real scanner against the classic fixture cache
# --------------------------------------------------------------------------- #
def test_scan_worker_emits_finished(qapp, classic_cache):
    app = QApplication.instance()
    runner = TaskRunner()
    spy_fin = QSignalSpy(runner.scanFinished)
    spy_prog = QSignalSpy(runner.progress)

    worker = runner.submit_scan(classic_cache.root, Config())
    assert isinstance(worker, ScanWorker)
    assert runner.busy and runner.active_label == f"scanning {classic_cache.root}"

    assert _pump(app, lambda: spy_fin.count() == 1 and not runner.busy), "scan never landed"
    scan = _args(spy_fin)[0][0]
    assert isinstance(scan, CacheScan)
    assert Path(str(scan.cache_root)).resolve() == classic_cache.root.resolve()
    assert {m.repo_id for m in scan.models} == {"acme/tiny-bert", "acme/tiny-gpt"}

    # req. 2 — first progress is the indeterminate (-1, "scanning <root>") emit
    prog = _args(spy_prog)
    assert prog[0][0] == -1 and "scanning" in prog[0][1]
    # bookkeeping cleaned up (req. 7): no leftovers, label gone
    assert runner.active_label is None and not runner._owners
    assert runner.wait(2000)


# --------------------------------------------------------------------------- #
# req. 3 — progress throttle + monotonicity + terminal 100 (acceptance bullet 2)
# --------------------------------------------------------------------------- #
def test_operation_progress_throttle(qapp):
    app = QApplication.instance()
    worker = OperationWorker(_fake_50_step_copy, label="copy-probe")
    spy_prog = QSignalSpy(worker.signals.progress)
    spy_fin = QSignalSpy(worker.signals.finished)

    pool = workers_mod.QThreadPool()
    pool.setMaxThreadCount(1)
    pool.start(worker)
    assert _pump(app, lambda: spy_fin.count() == 1), "operation never finished"
    assert pool.waitForDone(2000)

    percents = [a[0] for a in _args(spy_prog)]
    # subplan test plan: 50 × sleep(0.01) fake op must emit ≤ 25 progress values
    assert len(percents) <= 25, f"throttle leaked: {len(percents)} emits"
    # acceptance bullet 2: monotonic non-decreasing AND ending at exactly 100
    assert percents == sorted(percents), percents
    assert percents[-1] == 100
    assert worker.result == 50 * 2_000_000  # whatever fn returned reaches us


def _fake_50_step_copy(report: ProgressReporter, token: CancelToken) -> int:
    """The subplan's canonical fake op: 50 steps of sleep(0.01), byte progress."""
    total = 50 * 2_000_000
    for step in range(1, 51):
        time.sleep(0.01)
        token.raise_if_cancelled()
        report(step * 2_000_000, total, f"step {step}/50")
    return total


# --------------------------------------------------------------------------- #
# reqs. 3–4 — CancelToken unit behaviour + worker wiring
# --------------------------------------------------------------------------- #
def test_cancel_token():
    token = CancelToken()
    assert token.is_cancelled() is False
    token.raise_if_cancelled()  # must not raise while uncancelled
    token.cancel()
    assert token.is_cancelled() is True
    with pytest.raises(Cancelled):
        token.raise_if_cancelled()
    # workers expose their token through cancel()
    for worker in (ScanWorker(Path("/nowhere"), Config()),
                   OperationWorker(lambda r, t: None)):
        assert worker.cancel_token.is_cancelled() is False
        worker.cancel()
        assert worker.cancel_token.is_cancelled() is True


def test_scan_worker_cancel_before_start(qapp):
    """req. 2 (documented): a scan cancelled before it starts emits cancelled()."""
    app = QApplication.instance()
    worker = ScanWorker(Path("/nowhere-special"), Config())
    spy_c = QSignalSpy(worker.signals.cancelled)
    spy_f = QSignalSpy(worker.signals.finished)
    pool = workers_mod.QThreadPool()
    worker.cancel()          # before submit/start — the deterministic variant
    pool.start(worker)
    assert _pump(app, lambda: spy_c.count() == 1)
    assert spy_f.count() == 0 and worker.result is None


# --------------------------------------------------------------------------- #
# req. 8 / acceptance bullet 3 — failure path
# --------------------------------------------------------------------------- #
def test_failure_signal(qapp, monkeypatch, caplog):
    app = QApplication.instance()

    def boom(report: ProgressReporter, token: CancelToken):
        raise ValueError("kaboom")

    seen_messages: list[tuple[int, str]] = []

    def _qt_handler(_type, _ctx, msg):
        seen_messages.append((int(_type), msg))

    qInstallMessageHandler(_qt_handler)
    try:
        runner = TaskRunner()
        spy_fail = QSignalSpy(runner.operationFailed)
        spy_fin = QSignalSpy(runner.operationFinished)
        spy_canc = QSignalSpy(runner.operationCancelled)
        runner.submit_operation(boom, label="bad-op")
        assert _pump(app, lambda: spy_fail.count() == 1 and not runner.busy)

        message = _args(spy_fail)[0][0]
        # acceptance bullet 3: "ValueError" in the message; no crash anywhere
        assert "ValueError" in message and "kaboom" in message
        assert spy_fin.count() == 0 and spy_canc.count() == 0
        # req. 8: logger.exception also fired (caplog sees it via propagation)
        assert "kaboom" in caplog.text
        # no critical/fatal Qt messages were emitted while the exception flew
        crit = [m for t, m in seen_messages
                if t == int(QtMsgType.QtCriticalMsg) or t == int(QtMsgType.QtFatalMsg)]
        assert crit == []

        # the runner survived and accepts new work afterwards
        spy_fin2 = QSignalSpy(runner.operationFinished)
        runner.submit_operation(lambda r, t: "ok", label="after-fail")
        assert _pump(app, lambda: spy_fin2.count() == 1 and not runner.busy)
    finally:
        qInstallMessageHandler(None)


# --------------------------------------------------------------------------- #
# req. 5 — serialization, guard, pools, labels (acceptance bullet 4)
# --------------------------------------------------------------------------- #
def test_serialized_operations(qapp):
    app = QApplication.instance()
    runner = TaskRunner()

    # two private pools with the mandated thread counts
    assert runner._op_pool.maxThreadCount() == 1
    assert runner._scan_pool.maxThreadCount() == 2

    # (a) true single-thread execution: two directly-started runnables on the
    #     op pool must never overlap (shared concurrency counter)
    lock = threading.Lock()
    state = {"active": 0, "max_active": 0}

    def overlapping(_rep, _tok):
        with lock:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
        time.sleep(0.05)
        with lock:
            state["active"] -= 1
        return None

    a, b = OperationWorker(overlapping), OperationWorker(overlapping)
    runner._op_pool.start(a)
    runner._op_pool.start(b)
    assert runner._op_pool.waitForDone(5000)
    assert state["max_active"] == 1

    # (b) the guard: a second submit while one runs raises RuntimeError
    gate = threading.Event()

    def blocker(rep, tok):
        deadline = time.monotonic() + 5.0
        while not gate.is_set() and not tok.is_cancelled() and time.monotonic() < deadline:
            time.sleep(0.01)
        return "blocker-done"

    spy_fin = QSignalSpy(runner.operationFinished)
    first = runner.submit_operation(blocker, label="copy-op")
    assert runner._active_op is first            # registered synchronously at submit
    assert runner.busy and runner.active_label == "copy-op"
    with pytest.raises(RuntimeError, match="operation in progress"):
        runner.submit_operation(lambda r, t: None)
    # strong ref kept while running (req. 7)
    assert runner._active_op is first

    gate.set()
    assert _pump(app, lambda: spy_fin.count() == 1 and not runner.busy)
    assert _args(spy_fin)[0][0] == "blocker-done"
    assert runner.active_label is None
    # after finish a new operation submits fine again
    spy_fin2 = QSignalSpy(runner.operationFinished)
    runner.submit_operation(lambda r, t: "second", label="op-2")
    assert _pump(app, lambda: spy_fin2.count() == 1 and not runner.busy)
    assert runner.wait(2000)


# --------------------------------------------------------------------------- #
# req. 5 / acceptance bullet — cancel_current (operation + mid-flight scan)
# --------------------------------------------------------------------------- #
def test_runner_cancel_current(qapp, monkeypatch):
    app = QApplication.instance()
    runner = TaskRunner()

    def long_op(rep, tok):
        while not tok.is_cancelled():
            time.sleep(0.01)
        tok.raise_if_cancelled()   # cooperative exit ⇒ Cancelled path
        return "never"

    spy_c = QSignalSpy(runner.operationCancelled)
    spy_f = QSignalSpy(runner.operationFinished)
    runner.submit_operation(long_op, label="long")
    time.sleep(0.1)
    runner.cancel_current()
    assert _pump(app, lambda: spy_c.count() == 1 and not runner.busy)
    # acceptance bullet 3 (operation flavour): cancelled emitted, finished NOT
    assert spy_f.count() == 0
    assert runner.active_label is None


def test_scan_cancel_midflight_drops_result(qapp, monkeypatch):
    """req. 2: cancel during a scan ⇒ cancelled(), result discarded."""
    app = QApplication.instance()
    release = threading.Event()

    def slow_scan(root, config=None):
        deadline = time.monotonic() + 5.0
        while not release.is_set() and time.monotonic() < deadline:
            time.sleep(0.01)
        return CacheScan(cache_root=Path(str(root)) if root else Path("/x"))

    monkeypatch.setattr(workers_mod, "scan_cache", slow_scan)
    runner = TaskRunner()
    spy_c = QSignalSpy(runner.scanCancelled)
    spy_f = QSignalSpy(runner.scanFinished)
    runner.submit_scan(Path("/tmp/sp07-midflight"), Config())
    time.sleep(0.1)
    runner.cancel_current()
    release.set()
    assert _pump(app, lambda: spy_c.count() == 1 and not runner.busy)
    assert spy_f.count() == 0


# --------------------------------------------------------------------------- #
# reqs. 6–7 — no widgets, strong refs, disconnect after finish
# --------------------------------------------------------------------------- #
def test_worker_no_widget_access():
    """Subplan grep test: workers.py contains no QWidget/QMainWindow import.

    AST-based so prose mentions in docstrings don't trip it: neither an import
    from ``PySide6.QtWidgets`` nor a bare/qualified *usage* of a widget class
    name may appear anywhere in the module (req. 6 — workers touch only QObject
    signals and plain Python data).
    """
    source = Path(workers_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = {"QWidget", "QMainWindow", "QtWidgets", "QDialog", "QPushButton"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("PySide6.QtWidgets"), node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "PySide6.QtWidgets", alias.name
        elif isinstance(node, ast.Name):
            assert node.id not in forbidden, f"widget name used: {node.id}"
        elif isinstance(node, ast.Attribute):
            assert node.attr not in forbidden, f"widget attribute used: {node.attr}"


def test_disconnect_and_refs_after_finish(qapp):
    """req. 7 — strong refs dropped + signals disconnected once the task ends."""
    app = QApplication.instance()
    runner = TaskRunner()
    spy_prog = QSignalSpy(runner.progress)

    def quick(rep, tok):
        rep(1, 2, "tiny")
        return None

    worker = runner.submit_operation(quick, label="quick")
    # while running: referenced by the runner (strong-ref requirement)
    assert _pump(app, lambda: runner._active_op is worker)
    assert _pump(app, lambda: not runner.busy and spy_prog.count() >= 1)
    assert runner._active_op is None and runner._owners == {}

    before = spy_prog.count()
    # late emissions from the finished worker must NOT be relayed anymore
    worker.signals.progress.emit(50, "late")
    app.processEvents()
    assert spy_prog.count() == before
    # the wrapper itself stayed valid (autoDelete vetoed) — result recorded,
    # signals object intact; only the runner's connections were dropped
    assert worker.result is None
    assert isinstance(worker.signals, WorkerSignals)


# --------------------------------------------------------------------------- #
# req. 3 — ProgressReporter semantics pinned without any Qt machinery
# --------------------------------------------------------------------------- #
def test_progress_reporter_unit():
    got: list[tuple[int, str]] = []
    rep = ProgressReporter(lambda p, m: got.append((p, m)), label="job")

    # 30 rapid calls ⇒ only the first passes (throttle window is 50 ms)
    for i in range(1, 31):
        rep(i * 10, 1000, f"m{i}")
    assert len(got) == 1 and got[0] == (1, "m1")

    # once the window lapses the next call passes again; decreasing bytes are
    # clamped so percents never go backwards
    time.sleep(PROGRESS_MIN_INTERVAL_S + 0.02)
    rep(900, 1000, "late-high")                  # → 90 %
    time.sleep(PROGRESS_MIN_INTERVAL_S + 0.02)
    rep(500, 1000, "drop-back")                  # would be 50 % — clamped to 90
    assert [p for p, _ in got] == [1, 90, 90]

    # indeterminate totals yield the -1 sentinel
    seen2: list[tuple[int, str]] = []
    r2 = ProgressReporter(lambda p, m: seen2.append((p, m)))
    r2(0, 0, "unknown total")
    assert seen2 == [(-1, "unknown total")]

    # finish() forces exactly 100 as the last emit — immediately after a natural
    # emit (i.e. inside the throttle window) it must still pass through
    got.clear()
    rep.finish()
    assert got == [(100, "job done")]

    assert PROGRESS_MIN_INTERVAL_S == pytest.approx(0.05)


# --------------------------------------------------------------------------- #
# req. 9 — worker threads carry the documented names
# --------------------------------------------------------------------------- #
def test_worker_thread_names(qapp, monkeypatch):
    app = QApplication.instance()
    runner = TaskRunner()
    seen: list[str] = []

    def grab(rep, tok):
        seen.append(QThread.currentThread().objectName())
        return None

    real_scan_cache = workers_mod.scan_cache

    def recording_scan(root, config=None):
        seen.append(QThread.currentThread().objectName())
        return real_scan_cache(root, config)

    monkeypatch.setattr(workers_mod, "scan_cache", recording_scan)
    spy_op = QSignalSpy(runner.operationFinished)
    spy_scan = QSignalSpy(runner.scanFinished)
    runner.submit_operation(grab, label="names-op")
    runner.submit_scan(Path("/tmp/sp07-names"), Config())
    assert _pump(app, lambda: spy_op.count() == 1 and spy_scan.count() == 1
                 and not runner.busy)
    assert "hf-op" in seen and "hf-scan" in seen


# --------------------------------------------------------------------------- #
# misc — WorkerSignals shape (req. 1) + idle wait
# --------------------------------------------------------------------------- #
def test_worker_signals_contract():
    s = WorkerSignals()
    sigs = [s.started, s.progress, s.finished, s.failed, s.cancelled]
    assert len({id(x) for x in sigs}) == 5      # five distinct signal objects
    runner = TaskRunner()
    relays = {"scanFinished", "scanFailed", "scanCancelled", "operationFinished",
              "operationFailed", "operationCancelled", "progress"}
    for name in relays:
        assert hasattr(runner, name), f"TaskRunner missing relay signal {name}"
    assert runner.busy is False and runner.active_label is None
    assert runner.wait(100) is True             # idle pools answer immediately


# --------------------------------------------------------------------------- #
# SP-14 — multi-root ScanWorker / submit_scan
# --------------------------------------------------------------------------- #
from hf_analyst.models import LayoutKind, RootKind
from hf_analyst.roots import make_root
from hf_analyst.scanner import scan_cache


def test_scan_worker_multi_root_progress_and_finish(qapp, lmstudio_models, unsloth_models):
    app = QApplication.instance()
    runner = TaskRunner()
    roots = [
        make_root(RootKind.LMSTUDIO, lmstudio_models, label="LM Studio models"),
        make_root(RootKind.UNSLOTH, unsloth_models, label="Unsloth Studio models"),
    ]
    spy_fin = QSignalSpy(runner.scanFinished)
    spy_prog = QSignalSpy(runner.progress)

    worker = runner.submit_scan(None, Config(), roots=roots)
    assert isinstance(worker, ScanWorker)
    assert worker.label == "scanning cache trees"
    assert runner.busy

    assert _pump(app, lambda: spy_fin.count() == 1 and not runner.busy), "scan never landed"
    scan = _args(spy_fin)[0][0]
    assert isinstance(scan, CacheScan)
    assert [r.label for r in scan.roots] == ["LM Studio models", "Unsloth Studio models"]
    # per-root progress mapped to percent: 0% for root 0, 50% for root 1 of 2
    prog = _args(spy_prog)
    assert all(isinstance(p[0], int) for p in prog)
    messages = [p[1] for p in prog]
    assert any("scanning LM Studio models" in m for m in messages)
    assert any("scanning Unsloth Studio models" in m for m in messages)
    assert 0 in [p[0] for p in prog] and 50 in [p[0] for p in prog]
    assert runner.wait(2000)


def test_scan_worker_multi_root_cancel_before_start(qapp, lmstudio_models):
    app = QApplication.instance()
    root = make_root(RootKind.LMSTUDIO, lmstudio_models)

    worker = ScanWorker(None, Config(), roots=[root])
    spy_fin = QSignalSpy(worker.signals.finished)
    spy_cancel = QSignalSpy(worker.signals.cancelled)
    worker.cancel()                       # cancelled before the pool runs it
    pool = workers_mod.QThreadPool()
    pool.setMaxThreadCount(1)
    pool.start(worker)
    assert _pump(app, lambda: spy_cancel.count() == 1), "cancel never landed"
    assert spy_fin.count() == 0
    assert pool.waitForDone(2000)


def test_scan_worker_multi_root_cancel_between_roots(qapp, lmstudio_models, unsloth_models,
                                                     monkeypatch):
    app = QApplication.instance()
    runner = TaskRunner()
    roots = [
        make_root(RootKind.LMSTUDIO, lmstudio_models, label="LM Studio models"),
        make_root(RootKind.UNSLOTH, unsloth_models, label="Unsloth Studio models"),
    ]
    import hf_analyst.multiscan as multiscan_mod

    holder: dict[str, ScanWorker] = {}
    real_one = multiscan_mod._scan_one_root

    def cancel_after_first(root, cfg, table, cancel):
        result = real_one(root, cfg, table, cancel)
        if holder.get("worker") is not None:
            holder["worker"].cancel()      # cancel while root 1 was being scanned
            holder["worker"] = None
        return result

    monkeypatch.setattr(multiscan_mod, "_scan_one_root", cancel_after_first)
    spy_fin = QSignalSpy(runner.scanFinished)
    spy_cancel = QSignalSpy(runner.scanCancelled)

    worker = runner.submit_scan(None, Config(), roots=roots)
    holder["worker"] = worker
    assert _pump(app, lambda: spy_cancel.count() == 1 and not runner.busy), "cancel never landed"
    assert spy_fin.count() == 0          # result dropped


def test_submit_scan_signature_backward_compatible():
    import inspect

    sig = inspect.signature(TaskRunner.submit_scan)
    params = list(sig.parameters)
    assert params == ["self", "cache_root", "config", "roots"]
    assert sig.parameters["cache_root"].default is None
    assert sig.parameters["config"].default is None
    assert sig.parameters["roots"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["roots"].default is None

    wsig = inspect.signature(ScanWorker.__init__)
    assert wsig.parameters["cache_root"].default is None
    assert wsig.parameters["config"].default is None
    assert wsig.parameters["roots"].kind is inspect.Parameter.KEYWORD_ONLY
    # legacy positional construction still works
    w = ScanWorker("/tmp/hub", Config())
    assert w.cache_root is not None and w.roots is None
    w2 = ScanWorker()
    assert w2.cache_root is None and w2.roots is None
