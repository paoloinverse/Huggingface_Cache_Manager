"""The application's main window (SP-06).

Assembles the real UI around SP-05's model/delegates: toolbar in the exact
req.-1 order, debounced search on a second toolbar row, move-style toggle bound
to the config, status-bar widgets, selection-dependent action enabling with the
red Delete accent, menus (req. 6), config autoload/persistence incl. window
geometry/state/column widths via ``QByteArray`` base64 (req. 7) and an
empty-state guidance page when the cache root is missing (req. 9).

Scanning is **asynchronous** since SP-07: :meth:`MainWindow.start_scan` →
:meth:`MainWindow._start_scan` submits a ``ScanWorker`` to the window's
:class:`~hf_analyst.workers.TaskRunner`; results arrive via ``scanFinished`` →
:meth:`apply_scan`, progress via the status-bar progress bar + message, and the
status bar grows a Cancel button while anything runs (req. 10).  On close the
runner is cancelled and awaited for up to :data:`SHUTDOWN_WAIT_MS` before the
window may go away (req. 11).

Risk-note compliance: every fatal-ish surface goes through the overridable
:meth:`MainWindow._show_error`; dialogs are only opened from action handlers
(never during construction), so ``--self-test`` and offscreen tests stay modal-free.
"""
from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import (
    QByteArray,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QAction, QColor, QFontMetrics, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QToolBar,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from ..config import Config
from ..models import CacheScan, CacheState, ModelEntry, MoveStyle
from ..operations import (
    DeleteResult,
    MoveBatchResult,
    RedownloadBatchResult,
    execute_delete,
    execute_move,
    plan_delete,
    preflight_move,
    recover_journal,
    redownload_many,
)
from ..scanner import discover_cache_root, format_bytes, scan_cache
from ..workers import OperationWorker, TaskRunner
from .delegates import (
    RED,
    QuantDelegate,
    SizeDelegate,
    StateBadgeDelegate,
    StorageDelegate,
)
from .dialogs import (
    AboutDialog,
    DeleteDialog,
    MoveDialog,
    ProblemsDialog,
    SettingsDialog,
)
from .tree_model import COLUMN_COUNT, CacheFilterProxy, CacheTreeModel

__all__ = ["MainWindow", "SEARCH_DEBOUNCE_MS", "SHUTDOWN_WAIT_MS"]

#: req. 2 — search input debounce before the proxy filter re-evaluates
SEARCH_DEBOUNCE_MS = 150

#: SP-07 req. 11 — how long ``closeEvent`` waits for cancelled workers to exit
SHUTDOWN_WAIT_MS = 5000

#: maximum pixel width of the elided cache-root status label (req. 4)
ROOT_LABEL_MAX_WIDTH = 420

#: SP-10 — shown when the cache root sits on a read-only mount (actions disabled)
READ_ONLY_MESSAGE = (
    "Cache root is on a read-only mount — move, delete and redownload are disabled."
)


class ClickableLabel(QLabel):
    """A :class:`QLabel` that emits ``clicked`` on left press (states label)."""

    clicked = Signal()

    def mousePressEvent(self, event) -> None:  # pragma: no cover - Qt plumbing
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class MainWindow(QMainWindow):
    """Top-level window; see the module docstring for the SP-07 seam."""

    #: emitted when a MoveDialog is confirmed (SP-08 connects to this)
    moveRequested = Signal(object)   # dialogs.MoveRequest
    #: emitted when a DeleteDialog is double-confirmed (SP-09 connects)
    deleteRequested = Signal(object)  # dialogs.DeleteRequest
    #: emitted for Redownload Incomplete with the repo ids involved (SP-09)
    redownloadRequested = Signal(list)  # list[str]

    def __init__(
        self,
        config: Config | None = None,
        *,
        config_path: Path | str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("HF Cache Analyst")
        self.resize(1100, 640)

        # -- config (req. 7): autoloaded here when not injected --------------- #
        self._config = config if config is not None else Config.load(config_path)
        self._config_path = Path(config_path) if config_path is not None else None
        self._scan: CacheScan | None = None

        # -- model + proxy + tree (req. 1) ------------------------------------ #
        self._model = CacheTreeModel(self)
        self._proxy = CacheFilterProxy(self)
        self._proxy.setSourceModel(self._model)

        self._tree = QTreeView()
        self._tree.setModel(self._proxy)
        self._tree.setAlternatingRowColors(False)
        self._tree.setSelectionMode(QTreeView.SelectionMode.ExtendedSelection)
        # column delegates per SP-05 (cols 1..4; col 0/5 keep the default renderer,
        # their content lives in DisplayRole + ToolTipRole which Qt shows anyway)
        self._tree.setItemDelegateForColumn(1, StateBadgeDelegate(self._tree))
        self._tree.setItemDelegateForColumn(2, SizeDelegate(self._tree))
        self._tree.setItemDelegateForColumn(3, QuantDelegate(self._tree))
        self._tree.setItemDelegateForColumn(4, StorageDelegate(self._tree))

        # -- central: stacked tree page / empty-state guidance (req. 9) -------- #
        self._stack = QStackedWidget()
        self._empty_page = QWidget()
        empty_lay = QVBoxLayout(self._empty_page)
        empty_lay.addStretch(1)
        self.empty_label = QLabel("")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setWordWrap(True)
        self.empty_label.setMaximumWidth(680)
        empty_lay.addWidget(self.empty_label)
        empty_lay.addStretch(2)
        self._stack.addWidget(self._tree)
        self._stack.addWidget(self._empty_page)
        self.setCentralWidget(self._stack)

        self._build_actions()
        self._build_toolbars()
        self._build_menus()
        self._build_statusbar()

        # -- worker runner (SP-07 req. 10) -------------------------------------#
        self._runner = TaskRunner(self)
        self._wire_runner()
        # one-shot hook invoked by ``operationFinished`` *before* any default
        # handling — SP-08's move batch uses it for the status line, the custom
        # destination memory (req. 17) and the post-move rescan (req. 16).
        self._after_operation: object | None = None

        # -- wiring -------------------------------------------------------------#
        self._model.dataChanged.connect(self._on_model_data_changed)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._apply_search_now)
        self.edit_search.textChanged.connect(lambda _t: self._search_timer.start())

        # -- restore persisted UI state (req. 7) --------------------------------#
        self._sync_move_style_combo()
        self._apply_saved_column_widths()
        self._restore_window_state()

        self._update_action_states()
        self._refresh_status_labels()
        if self._config.load_warnings:
            self.statusBar().showMessage(" · ".join(self._config.load_warnings))

        # -- SP-08 handoff: clean up after a move that was killed mid-flight ---- #
        self._recovered_move_actions: list[dict] = []
        self._recover_interrupted_moves()

    # ------------------------------------------------------------------ #
    # public API (tests + SP-07/08/09 hooks)
    # ------------------------------------------------------------------ #
    @property
    def tree(self) -> QTreeView:
        return self._tree

    @property
    def proxy(self) -> CacheFilterProxy:
        return self._proxy

    @property
    def source_model(self) -> CacheTreeModel:
        return self._model

    @property
    def config(self) -> Config:
        return self._config

    @property
    def scan(self) -> CacheScan | None:
        return self._scan

    @property
    def runner(self) -> TaskRunner:
        """The window's :class:`TaskRunner` (SP-07; tests + SP-08/09 use it)."""
        return self._runner

    @property
    def stack(self) -> QStackedWidget:
        return self._stack

    @property
    def main_toolbar(self) -> QToolBar:
        return self._tb_main

    @property
    def filter_toolbar(self) -> QToolBar:
        return self._tb_filter

    @property
    def move_style_combo(self) -> QComboBox:
        return self.combo_move_style

    def checked_models(self) -> list[ModelEntry]:
        """Checked models in scan order (what Move/Delete/Redownload act on)."""
        return self._model.checked_models() if self._scan is not None else []

    def apply_scan(self, scan: CacheScan | None) -> None:
        """Install a fresh :class:`CacheScan` into the tree + status bar.

        Public because tests inject fixture scans directly (test plan) and
        SP-07's ScanWorker will call it from ``finished(CacheScan)``.
        """
        self._scan = scan
        self._model.set_scan(scan)
        root = Path(scan.cache_root) if scan is not None and scan.cache_root else None
        if root is None or not root.is_dir():
            shown = root if root is not None else "(no cache root configured)"
            self.empty_label.setText(
                f"No Hugging Face cache found at:\n{shown}\n\n"
                "Open File → Settings… to choose your cache folder "
                "(or set the HF_HUB_CACHE environment variable), then press Rescan Cache."
            )
            self._stack.setCurrentWidget(self._empty_page)
        else:
            self._stack.setCurrentWidget(self._tree)
        self._update_action_states()
        self._refresh_status_labels()

    def start_scan(self):
        """Public scan entry (Rescan/Refresh, ``main()``); returns the new scan.

        Seam for SP-07: this delegates to :meth:`_start_scan`, whose body is
        what the worker infrastructure replaces — callers never change.
        """
        return self._start_scan()

    def apply_config(self) -> None:
        """Re-sync UI bits derived from the config, then rescan (req. 7)."""
        self._sync_move_style_combo()
        self._apply_saved_column_widths()
        self.start_scan()

    @property
    def recovered_move_actions(self) -> list[dict]:
        """Actions taken by the startup journal-recovery sweep (SP-10 hook)."""
        return list(self._recovered_move_actions)

    def _recover_interrupted_moves(self) -> None:
        """SP-08 handoff / SP-10 startup hook — clean up after a crashed move.

        :func:`~hf_analyst.operations.recover_journal` sweeps the cache root for
        swap artefacts and every destination root for journals left by a move
        that was killed mid-flight.  The destination roots are the configured
        Hot/Cold paths plus the last custom destination — the only places this
        app ever moves models to — so with none configured the sweep is skipped
        entirely.  Best-effort housekeeping: never raises.
        """
        roots = [
            p for p in (
                self._config.hot_storage_path,
                self._config.cold_storage_path,
                self._config.last_custom_move_dir,
            )
            if str(p or "").strip()
        ]
        if not roots:
            return
        try:
            cache_root, _rule = discover_cache_root(self._config)
            actions: list[dict] = []
            for root in roots:
                actions.extend(recover_journal(cache_root, root))
        except Exception:  # pragma: no cover - recovery must never block startup
            return
        self._recovered_move_actions = actions
        if actions:
            self.statusBar().showMessage(
                f"Recovered {len(actions)} item(s) from an interrupted move.", 8000
            )

    # ------------------------------------------------------------------ #
    # construction helpers
    # ------------------------------------------------------------------ #
    def _build_actions(self) -> None:
        self.act_rescan = QAction("Rescan Cache", self)
        self.act_rescan.setObjectName("act_rescan")
        self.act_rescan.triggered.connect(self.start_scan)

        self.act_select_all = QAction("Select All", self)
        self.act_select_all.setObjectName("act_select_all")
        self.act_select_all.triggered.connect(self._model.check_all)

        self.act_unselect_all = QAction("Unselect All", self)
        self.act_unselect_all.setObjectName("act_unselect_all")
        self.act_unselect_all.triggered.connect(self._model.clear_checks)

        self.act_select_incomplete = QAction("Select Incomplete / Aborted", self)
        self.act_select_incomplete.setObjectName("act_select_incomplete")
        self.act_select_incomplete.triggered.connect(
            lambda: self._model.check_models(_is_incomplete_or_aborted)
        )

        self.act_expand_all = QAction("Expand All", self)
        self.act_expand_all.setObjectName("act_expand_all")
        self.act_expand_all.triggered.connect(self._tree.expandAll)

        self.act_collapse_all = QAction("Collapse All", self)
        self.act_collapse_all.setObjectName("act_collapse_all")
        self.act_collapse_all.triggered.connect(self._tree.collapseAll)

        self.act_redownload = QAction("Redownload Incomplete", self)
        self.act_redownload.setObjectName("act_redownload")
        self.act_redownload.setToolTip(
            "Re-download checked models whose state is Partial or Aborted"
        )
        self.act_redownload.triggered.connect(self._on_redownload)

        self.act_move_hot = QAction("Move to Hot", self)
        self.act_move_hot.setObjectName("act_move_hot")
        self.act_move_hot.triggered.connect(lambda: self._open_move("hot"))

        self.act_move_cold = QAction("Move to Cold", self)
        self.act_move_cold.setObjectName("act_move_cold")
        self.act_move_cold.triggered.connect(lambda: self._open_move("cold"))

        self.act_move_elsewhere = QAction("Move Elsewhere…", self)
        self.act_move_elsewhere.setObjectName("act_move_elsewhere")
        self.act_move_elsewhere.triggered.connect(lambda: self._open_move("elsewhere"))

        self.act_delete = QAction("Delete Selected", self)
        self.act_delete.setObjectName("act_delete")
        self.act_delete.setToolTip(
            "Delete checked models (two-step confirmation; shared blobs are kept by refcount)"
        )
        self.act_delete.triggered.connect(self._on_delete_clicked)

        # -- menus (req. 6) ----------------------------------------------------#
        self.act_import_config = QAction("Import Configuration…", self)
        self.act_import_config.setObjectName("act_import_config")
        self.act_import_config.triggered.connect(self._on_import_config)

        self.act_export_config = QAction("Export Configuration…", self)
        self.act_export_config.setObjectName("act_export_config")
        self.act_export_config.triggered.connect(self._on_export_config)

        self.act_reset_defaults = QAction("Reset to Defaults", self)
        self.act_reset_defaults.setObjectName("act_reset_defaults")
        self.act_reset_defaults.triggered.connect(self._on_reset_defaults)

        self.act_settings = QAction("Settings…", self)
        self.act_settings.setObjectName("act_settings")
        self.act_settings.triggered.connect(self._on_settings)

        self.act_quit = QAction("Quit", self)
        self.act_quit.setObjectName("act_quit")
        self.act_quit.setShortcut("Ctrl+Q")
        self.act_quit.triggered.connect(self.close)  # closeEvent persists config

        self.act_view_refresh = QAction("Refresh", self)
        self.act_view_refresh.setObjectName("act_view_refresh")
        self.act_view_refresh.triggered.connect(self.start_scan)

        self.act_about = QAction("About", self)
        self.act_about.setObjectName("act_about")
        self.act_about.triggered.connect(lambda: AboutDialog(self).exec())

    def _build_toolbars(self) -> None:
        # req. 1 — exact action order, separators between the five groups
        self._tb_main = QToolBar("Main", self)
        self._tb_main.setObjectName("mainToolBar")
        self._tb_main.setMovable(False)
        self.addToolBar(self._tb_main)

        tb = self._tb_main
        tb.addAction(self.act_rescan)
        tb.addSeparator()
        tb.addAction(self.act_select_all)
        tb.addAction(self.act_unselect_all)
        tb.addAction(self.act_select_incomplete)
        tb.addSeparator()
        tb.addAction(self.act_expand_all)
        tb.addAction(self.act_collapse_all)
        tb.addSeparator()
        tb.addAction(self.act_redownload)
        tb.addAction(self.act_move_hot)
        tb.addAction(self.act_move_cold)
        tb.addAction(self.act_move_elsewhere)
        tb.addAction(self.act_delete)
        tb.addSeparator()

        # req. 3 — move-style toggle (combo variant), bound to config + persisted
        self.combo_move_style = QComboBox()
        self.combo_move_style.setObjectName("comboMoveStyle")
        self.combo_move_style.addItem("Move & Symlink (keep usable)", MoveStyle.SYMLINK.value)
        self.combo_move_style.addItem("Prune & Move (detach)", MoveStyle.PRUNE.value)
        self.combo_move_style.setToolTip(
            "Default style for Move to Hot / Cold / Elsewhere (persisted in the config)"
        )
        self._updating_style_combo = False
        self.combo_move_style.currentIndexChanged.connect(self._on_move_style_changed)
        tb.addWidget(self.combo_move_style)

        # req. 2 — second toolbar row: debounced search line edit
        self.addToolBarBreak(Qt.ToolBarArea.TopToolBarArea)
        self._tb_filter = QToolBar("Filter", self)
        self._tb_filter.setObjectName("filterToolBar")
        self._tb_filter.setMovable(False)
        self.addToolBar(self._tb_filter)

        self.edit_search = QLineEdit()
        self.edit_search.setObjectName("editSearch")
        self.edit_search.setPlaceholderText("Filter by model, quant or state…")
        self.edit_search.setClearButtonEnabled(True)
        self.edit_search.setMinimumWidth(420)
        self._tb_filter.addWidget(self.edit_search)

    def _build_menus(self) -> None:
        mb = self.menuBar()
        m_file = mb.addMenu("File")
        m_file.addAction(self.act_import_config)
        m_file.addAction(self.act_export_config)
        m_file.addAction(self.act_reset_defaults)
        m_file.addSeparator()
        m_file.addAction(self.act_settings)
        m_file.addAction(self.act_quit)

        m_view = mb.addMenu("View")
        m_view.addAction(self.act_expand_all)
        m_view.addAction(self.act_collapse_all)
        m_view.addAction(self.act_view_refresh)

        m_help = mb.addMenu("Help")
        m_help.addAction(self.act_about)

    def _build_statusbar(self) -> None:
        sb = self.statusBar()
        # req. 4 — cache root label (elided; tooltip = real path + rule), summary,
        # last-scan time, state counts, hidden progress bar for SP-07's worker.
        self.lbl_root = QLabel("cache root: not scanned yet")
        sb.addWidget(self.lbl_root)
        self.lbl_summary = QLabel("")
        sb.addWidget(self.lbl_summary)

        self.lbl_states = ClickableLabel("")
        self.lbl_states.setCursor(Qt.CursorShape.PointingHandCursor)
        self.lbl_states.setToolTip("Show recorded problems for checked (or all) models")
        self.lbl_states.clicked.connect(self._on_states_clicked)
        sb.addPermanentWidget(self.lbl_states)

        self.lbl_scanned = QLabel("")
        sb.addPermanentWidget(self.lbl_scanned)

        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("progressBar")
        self.progress_bar.setMaximumWidth(180)
        self.progress_bar.setVisible(False)  # hidden until a worker runs (SP-07)
        sb.addPermanentWidget(self.progress_bar)

        # SP-07 req. 10 — Cancel button, only visible while the runner is busy
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setObjectName("cancelButton")
        self.btn_cancel.setToolTip(
            "Cancel the running scan/operation (cooperative; safe between steps)"
        )
        self.btn_cancel.setVisible(False)
        self.btn_cancel.clicked.connect(self._on_cancel_clicked)
        sb.addPermanentWidget(self.btn_cancel)

    # ------------------------------------------------------------------ #
    # scanning seam (req. 8 — SP-07 swaps in the worker here)
    # ------------------------------------------------------------------ #
    def _start_scan(self):
        """SP-07 req. 10 — submit an async ``ScanWorker``; return it (or ``None``).

        The result no longer comes back synchronously: it arrives via the
        runner's ``scanFinished`` relay → :meth:`apply_scan`.  While any worker
        runs the call is a no-op returning ``None`` (the Rescan button is
        disabled meanwhile; this also guards programmatic callers).
        """
        if self._runner.busy:
            return None
        worker = self._runner.submit_scan(None, self._config)
        self._refresh_busy_ui()
        return worker

    def _do_scan(self):
        """Synchronous scan helper — the pre-SP-07 code path.

        Kept for tests/tools that want blocking behaviour; the application
        itself scans through :meth:`_start_scan` + the TaskRunner now.
        """
        app = QApplication.instance()
        if app is not None:
            app.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            # ``None`` root ⇒ discovery through config override → env → default,
            # with the winning rule recorded on scan.source (req. 4 tooltip).
            scan = scan_cache(None, self._config)
        finally:
            if app is not None:
                app.restoreOverrideCursor()
        self.apply_scan(scan)
        return scan

    # ------------------------------------------------------------------ #
    # worker integration (SP-07 reqs. 10/11)
    # ------------------------------------------------------------------ #
    def _wire_runner(self) -> None:
        """Connect the runner's relay signals once; slots run on this thread."""
        r = self._runner
        r.progress.connect(self._on_worker_progress)
        r.scanFinished.connect(self._on_scan_finished)
        r.scanFailed.connect(self._on_scan_failed)
        r.scanCancelled.connect(self._on_scan_cancelled)
        r.operationFinished.connect(self._on_operation_finished)
        r.operationFailed.connect(self._on_operation_failed)
        r.operationCancelled.connect(self._on_operation_cancelled)

    def _on_worker_progress(self, percent: int, message: str) -> None:
        """req. 10 — relayed progress → status-bar bar + message."""
        if percent < 0:                      # indeterminate work in flight
            self.progress_bar.setRange(0, 0)
            self.progress_bar.setValue(0)
        else:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(int(percent))
        if message:
            self.statusBar().showMessage(message)

    def _on_scan_finished(self, scan: CacheScan) -> None:
        self.apply_scan(scan)
        self._refresh_busy_ui()

    def _on_scan_failed(self, message: str) -> None:
        self._refresh_busy_ui()
        self._show_error(f"Cache scan failed:\n{message}")

    def _on_scan_cancelled(self) -> None:
        self._refresh_busy_ui()
        self.statusBar().showMessage("Scan cancelled", 5000)

    def _on_operation_finished(self, result: object) -> None:
        self._refresh_busy_ui()
        hook, self._after_operation = self._after_operation, None
        if hook is not None:
            try:
                hook(result)   # SP-08 move batch: status line + rescan (req. 16)
            except Exception as exc:  # a broken hook must never strand the UI
                self.statusBar().showMessage(f"Operation finished ({exc})", 8000)
        else:
            self.statusBar().showMessage("Operation finished", 5000)

    def _on_operation_failed(self, message: str) -> None:
        # req. 10 — error box; routed through the overridable seam (risk note).
        # SP-08: a MoveBlocked/MoveFailed raised inside the batch surfaces here.
        self._after_operation = None
        self._refresh_busy_ui()
        self._show_error(message)

    def _on_operation_cancelled(self) -> None:
        # exact status word per req. 10 (SP-08: cancelled moves rolled back)
        self._after_operation = None
        self._refresh_busy_ui()
        self.statusBar().showMessage("Cancelled", 5000)

    def _on_cancel_clicked(self) -> None:
        self.btn_cancel.setEnabled(False)   # re-enabled by _refresh_busy_ui
        self.statusBar().showMessage("Cancelling…", 3000)
        self._runner.cancel_current()

    def start_operation(self, fn, *, label: str = "operation") -> OperationWorker | None:
        """SP-08/SP-09 entry point: submit an operation **with busy-UI gating**.

        ``fn(reporter, token)`` runs on the single-threaded op pool; terminal
        results arrive via the runner relays wired in :meth:`_wire_runner`
        (``operationFinished`` / ``operationFailed`` → error box /
        ``operationCancelled`` → status "Cancelled"), each followed by an
        automatic busy-UI refresh.  Propagates the runner's
        ``RuntimeError("operation in progress")`` while another operation runs
        (req. 5); a concurrently running *scan* is allowed — the pools are
        separate and dialog plans carry their own model lists.
        """
        worker = self._runner.submit_operation(fn, label=label)
        self._refresh_busy_ui()
        return worker

    def _refresh_busy_ui(self) -> None:
        """Show/hide progress + Cancel and re-gate the action buttons."""
        busy = self._runner.busy
        self.progress_bar.setVisible(busy)
        self.btn_cancel.setVisible(busy)
        self.btn_cancel.setEnabled(True)
        if not busy:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
        self._update_action_states()

    # ------------------------------------------------------------------ #
    # UI state refresh
    # ------------------------------------------------------------------ #
    def _on_model_data_changed(self, _top_left, _bottom_right, roles) -> None:
        check_role = int(Qt.ItemDataRole.CheckStateRole)
        if check_role in [int(r) for r in roles]:
            self._update_action_states()
            self._refresh_status_labels()

    def _update_action_states(self) -> None:
        """req. 5 — enabling driven by the *checked* models, not view selection.

        SP-07 req. 10 additionally gates every action off while a worker runs
        (Rescan included), so the busy UI can never be stacked on top of a scan.
        SP-10: a read-only cache root disables every destructive action (move,
        delete, redownload) — the engines would refuse anyway, the UI just
        never offers them.
        """
        blocked = self._runner.busy
        read_only = bool(self._scan is not None and self._scan.read_only)
        checked = self.checked_models()
        has_checked = bool(checked) and not blocked and not read_only
        any_incomplete = (not blocked) and (not read_only) and any(
            _is_incomplete_or_aborted(m) for m in checked
        )
        self.act_rescan.setEnabled(not blocked)
        self.act_redownload.setEnabled(any_incomplete)
        for act in (self.act_move_hot, self.act_move_cold, self.act_move_elsewhere):
            act.setEnabled(has_checked)
        self.act_delete.setEnabled(has_checked)

    def _refresh_status_labels(self) -> None:
        scan = self._scan
        if scan is None:
            self.lbl_summary.setText("")
            self.lbl_states.setText("")
            self.lbl_scanned.setText("not scanned")
            return
        if scan.read_only:
            # SP-10 — destructive actions are disabled; say why.
            self.statusBar().showMessage(READ_ONLY_MESSAGE, 8000)

        # state counts (req. 4 sketch "3 ✓ 1 ! 0 ✗"; unknown appended only when > 0)
        counts = {s.value: 0 for s in CacheState}
        for m in scan.models:
            counts[getattr(m.state, "value", str(m.state))] += 1
        parts = [
            f"{counts['complete']} ✓",
            f"{counts['partial']} !",
            f"{counts['aborted']} ✗",
        ]
        if counts["unknown"]:
            parts.append(f"{counts['unknown']} ?")
        self.lbl_states.setText("  ".join(parts))

        # summary: total models · checked · checked exclusive bytes (what delete reclaims)
        stats = self._model.stats()
        self.lbl_summary.setText(
            f"{stats['total_models']} models · {stats['checked_count']} checked · "
            f"{format_bytes(stats['checked_exclusive_bytes'])} checked"
        )

        # last scan time
        if scan.scanned_at is not None:
            local = scan.scanned_at.astimezone()
            self.lbl_scanned.setText(f"scanned {local.strftime('%H:%M:%S')}")
            self.lbl_scanned.setToolTip(scan.scanned_at.isoformat())
        else:
            self.lbl_scanned.setText("")

        self._update_root_label()

    def _update_root_label(self) -> None:
        scan = self._scan
        if scan is None or not scan.cache_root:
            self.lbl_root.setText("cache root: not scanned yet")
            self.lbl_root.setToolTip("")
            return
        full = str(scan.cache_root)
        ro = bool(scan.read_only)
        display = f"{full} (READ-ONLY)" if ro else full
        fm = QFontMetrics(self.lbl_root.font())
        elided = fm.elidedText(display, Qt.TextElideMode.ElideMiddle, ROOT_LABEL_MAX_WIDTH)
        self.lbl_root.setText(elided)
        lines = [f"Cache root: {scan.cache_root}"]
        if scan.real_root and str(scan.real_root) != full:
            lines.append(f"Real path: {scan.real_root}")
        lines.append(f"Discovery rule: {scan.source or 'unknown'}")
        if ro:
            lines.append("WARNING: read-only mount — move/delete actions disabled.")
        self.lbl_root.setToolTip("\n".join(lines))

    def resizeEvent(self, event) -> None:  # keep the elision honest on resizes
        super().resizeEvent(event)
        self._update_root_label()

    # ------------------------------------------------------------------ #
    # search (req. 2)
    # ------------------------------------------------------------------ #
    def _apply_search_now(self) -> None:
        self._proxy.set_search_text(self.edit_search.text())

    # ------------------------------------------------------------------ #
    # move-style toggle (req. 3)
    # ------------------------------------------------------------------ #
    def _sync_move_style_combo(self) -> None:
        idx = 1 if self._config.default_move_style == MoveStyle.PRUNE else 0
        self._updating_style_combo = True
        try:
            self.combo_move_style.setCurrentIndex(idx)
        finally:
            self._updating_style_combo = False

    def _on_move_style_changed(self, index: int) -> None:
        if getattr(self, "_updating_style_combo", False):
            return
        style = MoveStyle.PRUNE if index == 1 else MoveStyle.SYMLINK
        if self._config.default_move_style != style:
            self._config.default_move_style = style
            self._persist(message="Move style saved.")

    # ------------------------------------------------------------------ #
    # action handlers — dialogs open, execution is stubbed until SP-08/SP-09
    # ------------------------------------------------------------------ #
    def _open_move(self, preset: str) -> None:
        checked = self.checked_models()
        if not checked:  # actions are disabled anyway; belt & braces
            return
        if preset in ("hot", "cold") and not str(
            getattr(self._config, f"{preset}_storage_path", "") or ""
        ).strip():
            # SP-08 req. 16 — the tier path is unset: guide through Settings first,
            # then continue into MoveDialog with that preset only once it exists.
            dlg = SettingsDialog(self._config, save_path=self._config_path, parent=self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            if not str(getattr(self._config, f"{preset}_storage_path", "") or "").strip():
                self.statusBar().showMessage(
                    f"{preset.capitalize()} storage is still not configured.", 8000
                )
                return
        dlg = MoveDialog(checked, self._config, preset=preset, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._on_move(dlg.build_request())

    def _on_move(self, request) -> None:
        """SP-08 req. 16 — run a confirmed :class:`MoveRequest` through the op pool.

        Emits ``moveRequested`` (public signal contract), then submits ONE
        operation that walks the models **sequentially** — each with its own
        preflight + execute, so PRUNE commits recompute blob refcounts from disk
        and moving two models sharing a blob in one go stays safe.  Refusals
        (``MoveBlocked``) surface as ``operationFailed`` → error box with the
        code+reason; cancellation rolls back and shows "Cancelled".  Success:
        status line, custom-destination memory (req. 17) and a rescan.
        """
        self.moveRequested.emit(request)
        models = list(getattr(request, "models", None) or [])
        dest_root = getattr(request, "dest_root", None)
        if not models or dest_root is None:
            self.statusBar().showMessage("Move aborted: no destination selected.", 8000)
            return
        style = getattr(request, "style", MoveStyle.SYMLINK)
        dest_path = Path(dest_root)

        def run_batch(reporter, token) -> MoveBatchResult:
            results = []
            t0 = time.perf_counter()
            for m in models:
                token.raise_if_cancelled()   # between models (the engine checks per chunk/file)
                plan = preflight_move(m, dest_path, style, self._scan, self._config)
                results.append(execute_move(plan, progress=reporter, cancel=token))
            return MoveBatchResult(
                models_moved=len(results),
                moved_bytes=sum(r.moved_bytes for r in results),
                duration_s=time.perf_counter() - t0,
                warnings=[w for r in results for w in r.warnings],
            )

        def after(result: object) -> None:
            # req. 17 — remember a *custom* destination once the move succeeded
            known = set()
            for attr in ("hot_storage_path", "cold_storage_path"):
                value = str(getattr(self._config, attr, "") or "").strip()
                if value:
                    known.add(str(Path(value).expanduser().absolute()))
            if str(dest_path.absolute()) not in known:
                self._config.last_custom_move_dir = str(dest_path)
                self._persist()   # save failure only status-messages (req. 7 pattern)
            batch = result if isinstance(result, MoveBatchResult) else None
            n = int(getattr(batch, "models_moved", len(models)))
            msg = (
                f"Moved {n} model{'' if n == 1 else 's'}, "
                f"{format_bytes(int(getattr(batch, 'moved_bytes', 0)))} in "
                f"{float(getattr(batch, 'duration_s', 0.0)):.1f} s"
            )
            warns = list(getattr(batch, "warnings", ()) or ())
            if warns:
                msg += f" · {len(warns)} warning(s)"
            self.statusBar().showMessage(msg, 15000)
            self.start_scan()   # req. 16 — rescan after the operation finished

        self._after_operation = after
        worker = self.start_operation(run_batch, label=f"move {len(models)} model(s)")
        if worker is None:      # a runner guard fired (busy) — drop the hook again
            self._after_operation = None

    def _on_delete_clicked(self) -> None:
        checked = self.checked_models()
        if not checked:
            return
        dlg = DeleteDialog(checked, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._on_delete(dlg.build_request())

    def _on_delete(self, request) -> None:
        """SP-09 — run a double-confirmed :class:`DeleteRequest` through the op pool.

        Emits ``deleteRequested`` (public signal contract), then submits ONE
        operation that builds a fresh :func:`plan_delete` (refcounts from disk)
        and runs :func:`execute_delete` with the request's ``confirmed`` flag —
        the hard gate: a False flag raises ``DeleteNotConfirmed`` → error box,
        nothing deleted.  Success: status line ``Deleted N models, X freed`` and
        a rescan; partial failures are listed in the status line + error box.
        """
        self.deleteRequested.emit(request)
        models = list(getattr(request, "models", None) or [])
        if not models:
            self.statusBar().showMessage("Delete aborted: no models selected.", 8000)
            return
        delete_targets = set(getattr(request, "delete_targets", None) or ())
        confirmed = bool(getattr(request, "confirmed", False))
        cache_root = self._scan.cache_root if self._scan is not None else None

        def run_delete(reporter, token) -> DeleteResult:
            plan = plan_delete(
                models, include_target=False,
                delete_targets=delete_targets, cache_root=cache_root,
            )
            return execute_delete(plan, confirmed=confirmed, progress=reporter, cancel=token)

        def after(result: object) -> None:
            res = result if isinstance(result, DeleteResult) else DeleteResult()
            n = len(res.deleted_models)
            msg = (
                f"Deleted {n} model{'' if n == 1 else 's'}, "
                f"{format_bytes(res.freed_bytes)} freed"
            )
            if res.errors:
                msg += f" · {len(res.errors)} error(s)"
            if res.warnings:
                msg += f" · {len(res.warnings)} warning(s)"
            self.statusBar().showMessage(msg, 15000)
            if res.errors:
                self._show_error("Delete finished with errors:\n" + "\n".join(res.errors))
            self.start_scan()   # refresh the tree (deleted models gone, refcounts changed)

        self._after_operation = after
        worker = self.start_operation(run_delete, label=f"delete {len(models)} model(s)")
        if worker is None:      # a runner guard fired (busy) — drop the hook again
            self._after_operation = None

    def _on_redownload(self) -> None:
        """SP-09 — resume every checked PARTIAL/ABORTED model via huggingface_hub.

        Emits ``redownloadRequested`` with the repo ids, then submits ONE
        operation that calls :func:`redownload` sequentially (cancellation is
        honoured between models — an in-flight download runs to completion),
        followed by a rescan so the model comes back ``COMPLETE`` (or still
        ``PARTIAL`` with the new ``.incomplete`` set).  Failures land in
        ``RedownloadResult.error`` and are surfaced in the status line + error box.
        """
        checked = [m for m in self.checked_models() if _is_incomplete_or_aborted(m)]
        if not checked:
            return
        ids = [m.repo_id for m in checked]
        self.redownloadRequested.emit(ids)
        cache_dir = self._scan.cache_root if self._scan is not None else None
        if cache_dir is None:
            self.statusBar().showMessage("Redownload aborted: no cache root.", 8000)
            return

        def run_batch(reporter, token) -> RedownloadBatchResult:
            return redownload_many(ids, cache_dir, progress=reporter, cancel=token)

        def after(result: object) -> None:
            batch = result if isinstance(result, RedownloadBatchResult) else None
            n = int(getattr(batch, "models_downloaded", 0))
            msg = (
                f"Redownloaded {n} model{'' if n == 1 else 's'}, "
                f"{format_bytes(int(getattr(batch, 'downloaded_bytes', 0)))} in "
                f"{float(getattr(batch, 'duration_s', 0.0)):.1f} s"
            )
            errors = list(getattr(batch, "errors", ()) or ())
            if errors:
                msg += f" · {len(errors)} error(s)"
            self.statusBar().showMessage(msg, 15000)
            if errors:
                self._show_error("Redownload finished with errors:\n" + "\n".join(errors))
            self.start_scan()   # req. 8: the model must come back COMPLETE / re-partial

        self._after_operation = after
        worker = self.start_operation(run_batch, label=f"redownload {len(ids)} model(s)")
        if worker is None:
            self._after_operation = None

    def _on_states_clicked(self) -> None:
        self.show_problems()

    # ------------------------------------------------------------------ #
    # problems dialog (req. 14 + states-label affordance)
    # ------------------------------------------------------------------ #
    def make_problems_dialog(self) -> ProblemsDialog:
        """Builder split from ``show_problems`` so tests never hit a modal loop.

        Pool = checked models; when nothing is checked, every scanned model (the
        label only matters once something is wrong somewhere).
        """
        pool = self.checked_models()
        if not pool and self._scan is not None:
            pool = list(self._scan.models)
        return ProblemsDialog(pool, parent=self)

    def show_problems(self) -> None:
        self.make_problems_dialog().exec()

    # ------------------------------------------------------------------ #
    # menus: settings / import / export / reset (req. 6 + 7)
    # ------------------------------------------------------------------ #
    def _on_settings(self) -> None:
        dlg = SettingsDialog(self._config, save_path=self._config_path, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.apply_config()  # req. 7: changes → apply → rescan (tier labels change)

    def _on_import_config(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        path, _flt = QFileDialog.getOpenFileName(
            self, "Import Configuration", "", "JSON (*.json);;All files (*)"
        )
        if not path:
            return
        try:
            warnings = self._config.import_json(path)
        except ValueError as exc:
            self._show_error(str(exc))
            return
        self.statusBar().showMessage(" · ".join(warnings) or "Configuration imported.", 10000)
        self.apply_config()

    def _on_export_config(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        path, _flt = QFileDialog.getSaveFileName(
            self, "Export Configuration", "config.json", "JSON (*.json);;All files (*)"
        )
        if not path:
            return
        try:
            self._config.export_json(path)
        except OSError as exc:
            self._show_error(f"Export failed:\n{exc}")
            return
        self.statusBar().showMessage(f"Configuration exported to {path}", 10000)

    def _on_reset_defaults(self) -> None:
        self._config.reset()
        self._persist(message="Settings reset to defaults.")
        self.apply_config()

    # ------------------------------------------------------------------ #
    # config persistence (req. 7) — geometry/state/widths live ONLY here
    # ------------------------------------------------------------------ #
    def _persist(self, message: str | None = None) -> bool:
        try:
            self._config.save(self._config_path)
        except OSError as exc:
            self.statusBar().showMessage(f"Could not save settings: {exc}", 10000)
            return False
        if message:
            self.statusBar().showMessage(message, 5000)
        return True

    def closeEvent(self, event) -> None:
        # SP-07 req. 11 — stop workers before the window (and their pools) die
        if not self._shutdown_workers():
            event.ignore()
            return
        try:
            self._config.window_geometry = _bytes_to_str(self.saveGeometry())
            self._config.window_state = _bytes_to_str(self.saveState())
            self._config.column_widths = [
                max(0, int(self._tree.columnWidth(i))) for i in range(COLUMN_COUNT)
            ]
        except Exception as exc:  # pragma: no cover - defensive; keeps close alive
            self.statusBar().showMessage(f"Could not capture window state: {exc}", 8000)
            super().closeEvent(event)
            return
        try:
            self._config.save(self._config_path)
        except OSError as exc:
            # req. 7: non-fatal message box, routed for test override (risk note)
            self._show_error(f"Settings could not be saved:\n{exc}")
        super().closeEvent(event)

    def _shutdown_workers(self) -> bool:
        """req. 11 — cancel everything running and wait up to ``SHUTDOWN_WAIT_MS``.

        Returns ``True`` when it is safe to close (nothing was running, or the
        pools went idle in time).  When an operation is *still* mid-copy after
        the grace period the user is asked before force-quitting — SP-08's move
        journal will make such an interruption recoverable.
        """
        runner = self._runner
        if not runner.busy:
            return True
        runner.cancel_current()
        if runner.wait(SHUTDOWN_WAIT_MS):
            return True
        return self._ask_shutdown(
            "A file operation is still running.\n\n"
            "Closing now interrupts it mid-copy; the cache stays consistent on "
            "disk, but the move may need to be repeated later.\n\nQuit anyway?"
        )

    def _ask_shutdown(self, text: str) -> bool:
        """Overridable (risk note): shutdown confirm — ``True`` = quit anyway."""
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            "HF Cache Analyst",
            text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
            parent=self,
        )
        return box.exec() == int(QMessageBox.DialogCode.Yes)

    def _restore_window_state(self) -> None:
        try:
            if self._config.window_geometry:
                qba = QByteArray.fromBase64(str(self._config.window_geometry).encode("ascii"))
                if not qba.isEmpty():
                    self.restoreGeometry(qba)
            if self._config.window_state:
                qba = QByteArray.fromBase64(str(self._config.window_state).encode("ascii"))
                if not qba.isEmpty():
                    self.restoreState(qba)
        except Exception as exc:  # corrupt/foreign blob → ignore, say so once
            self.statusBar().showMessage(f"Ignoring saved window state: {exc}", 8000)

    def _apply_saved_column_widths(self) -> None:
        widths = list(self._config.column_widths or [])
        header = self._tree.header()
        if any(w > 0 for w in widths):
            header.setStretchLastSection(False)
            for i, w in enumerate(widths[:COLUMN_COUNT]):
                if w > 0:
                    self._tree.setColumnWidth(i, int(w))
        else:
            header.setStretchLastSection(True)

    def _show_error(self, text: str) -> None:
        """Overridable (risk note): no unconditional modal boxes on test paths."""
        QMessageBox.critical(self, "HF Cache Analyst", text)

    # ------------------------------------------------------------------ #
    # delete-button red accent (req. 5) — buttons exist only after polish,
    # so style lazily here and retry from showEvent
    # ------------------------------------------------------------------ #
    def _style_delete_button(self) -> bool:
        btn = self._tb_main.widgetForAction(self.act_delete)
        if btn is None:
            return False
        pal = btn.palette()
        pal.setColor(QPalette.ColorRole.ButtonText, QColor(RED))
        btn.setPalette(pal)
        btn.setStyleSheet(f"QToolButton {{ color: {RED}; font-weight: bold; }}")
        return True

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._style_delete_button()


# --------------------------------------------------------------------------- #
# module helpers
# --------------------------------------------------------------------------- #
def _is_incomplete_or_aborted(m: ModelEntry) -> bool:
    """req. 5 predicate — tolerant of raw-string states from hand-built scans."""
    value = getattr(m.state, "value", m.state)
    return value in (CacheState.PARTIAL.value, CacheState.ABORTED.value)


def _bytes_to_str(qba: QByteArray | None) -> str | None:
    """QByteArray → base64 ``str`` for persistence; ``None`` when empty."""
    if qba is None or qba.isEmpty():
        return None
    return bytes(qba.toBase64()).decode("ascii")


# --- SP-08/SP-09: move/delete/redownload plug into runner.submit_operation +
# --- the moveRequested / deleteRequested / redownloadRequested signals ------
