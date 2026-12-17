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
from PySide6.QtGui import QAction, QColor, QFontMetrics, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QToolBar,
    QToolButton,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from ..config import Config
from ..models import (
    CacheScan,
    CacheState,
    LayoutKind,
    ModelEntry,
    ModelRoot,
    MoveStyle,
    RootKind,
    root_for_model,
)
from ..multiscan import scan_roots
from ..operations import (
    DeleteBatchResult,
    MoveBatchResult,
    RedownloadBatchResult,
    execute_delete,
    execute_move,
    plan_delete,
    preflight_move,
    recover_journal,
    redownload_many,
)
from ..roots import discover_roots, normalize_root_path
from ..scanner import discover_cache_root, format_bytes
from ..workers import OperationWorker, TaskRunner
from .delegates import (
    GREY,
    RED,
    QuantDelegate,
    SizeDelegate,
    StateBadgeDelegate,
    StorageDelegate,
    kind_color,
)
from .dialogs import (
    AboutDialog,
    DeleteDialog,
    MoveDialog,
    ProblemsDialog,
    RootsDialog,
    SettingsDialog,
)
from .tree_model import COLUMN_COUNT, CacheFilterProxy, CacheTreeModel, RootNode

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

#: SP-14 — status text when only read-only models are checked
READ_ONLY_ACTION_MESSAGE = (
    "The selected model(s) are on a read-only tree — move, delete and redownload are disabled."
)

#: SP-14 — status text when redownload has no eligible HF models
REDOWNLOAD_HF_ONLY_MESSAGE = "Redownload is only available for Hugging Face cache models"

#: SP-14 — `+ Add tree` menu entries (kind → label)
ADD_TREE_KINDS = (
    (RootKind.HF_CACHE, "Hugging Face cache…"),
    (RootKind.MODELS_FOLDER, "Models folder…"),
    (RootKind.UNSLOTH, "Unsloth Studio models…"),
    (RootKind.LMSTUDIO, "LM Studio models…"),
)


def _kind_dot_icon(color: str, size: int = 10) -> QIcon:
    """Small coloured dot icon for root chips (kind colour swatch, SP-14 req. 2)."""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(QColor(color))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(1, 1, size - 2, size - 2)
    finally:
        painter.end()
    return QIcon(pm)


def _legacy_root_for(scan: CacheScan) -> ModelRoot:
    """Synthesised single root for legacy scans without ``scan.roots`` (ADL-52)."""
    return ModelRoot(
        id="hf-main",
        kind=RootKind.HF_CACHE,
        path=Path(scan.cache_root) if scan.cache_root is not None else None,
        label="Hugging Face cache",
        source=scan.source or "",
        enabled=True,
        user_defined=False,
        exists=bool(scan.cache_root),
        real_path=Path(scan.real_root) if scan.real_root is not None else None,
        layout=LayoutKind.HF_HUB,
        read_only=bool(scan.read_only),
        mount=scan.mount,
        model_count=len(scan.models),
        total_unique_bytes=int(scan.total_unique_bytes or 0),
        total_logical_bytes=int(scan.total_logical_bytes or 0),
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
        run_roots: list[ModelRoot] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("HF Cache Analyst")
        self.resize(1100, 640)

        # -- config (req. 7): autoloaded here when not injected --------------- #
        self._config = config if config is not None else Config.load(config_path)
        self._config_path = Path(config_path) if config_path is not None else None
        self._scan: CacheScan | None = None
        # SP-15: run-only root list (CLI ``--root``/``--no-auto-roots``/``--cache``)
        # — scanned instead of discovery, never written to the config file.
        self._run_roots: list[ModelRoot] | None = (
            list(run_roots) if run_roots else None
        )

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
        self._build_tree_bar()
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
        self._tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._on_tree_context_menu)

        # SP-14: expansion preservation across rescans
        self._expanded_root_ids: set[str] = set()
        self._known_root_ids: set[str] = set()
        self._expansion_initialized = False
        self.root_chips: dict[str, QToolButton] = {}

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
        SP-07's ScanWorker will call it from ``finished(CacheScan)``.  SP-14:
        rebuilds the root chips, restores expanded roots and gates the empty
        state on *any* root existing.
        """
        previous_expanded = self._snapshot_expanded_roots() if self._scan is not None else None
        self._scan = scan
        self._model.set_scan(scan)
        self._rebuild_tree_chips(scan)
        if not self._any_root_exists(scan):
            root = Path(scan.cache_root) if scan is not None and scan.cache_root else None
            shown = root if root is not None else "(no cache root configured)"
            self.empty_label.setText(
                f"No Hugging Face cache found at:\n{shown}\n\n"
                "Use + Add tree above to add a models folder or another cache tree, "
                "or open File → Settings… to choose your cache folder "
                "(or set the HF_HUB_CACHE environment variable), then press Rescan Cache."
            )
            self._stack.setCurrentWidget(self._empty_page)
        else:
            self._stack.setCurrentWidget(self._tree)
        self._restore_expanded_roots(previous_expanded)
        self._update_action_states()
        self._refresh_status_labels()

    # -- SP-14: empty-state gate + expansion preservation ------------------- #
    @staticmethod
    def _any_root_exists(scan: CacheScan | None) -> bool:
        """True when at least one cache tree exists on disk (empty-state gate)."""
        if scan is None:
            return False
        roots = list(getattr(scan, "roots", None) or ())
        if roots:
            for root in roots:
                if getattr(root, "exists", False):
                    return True
                if root.path is not None:
                    try:
                        if Path(root.path).is_dir():
                            return True
                    except (OSError, ValueError, RuntimeError):
                        pass
            return False
        # legacy single-root scan (no roots list): keep the SP-06 behaviour
        if not scan.cache_root:
            return False
        try:
            return Path(scan.cache_root).is_dir()
        except (OSError, ValueError, RuntimeError):
            return False

    def _snapshot_expanded_roots(self) -> set[str]:
        expanded: set[str] = set()
        for rid in self._model.root_ids():
            src_idx = self._model.index_for_root(rid)
            if not src_idx.isValid():
                continue
            proxy_idx = self._proxy.mapFromSource(src_idx)
            if proxy_idx.isValid() and self._tree.isExpanded(proxy_idx):
                expanded.add(rid)
        return expanded

    def _restore_expanded_roots(self, previous: set[str] | None) -> None:
        current = list(self._model.root_ids())
        current_set = set(current)
        if previous is None or not self._expansion_initialized:
            desired = set(current)                      # first load: expand every root
            self._expansion_initialized = True
        else:
            desired = set(previous) | (current_set - self._known_root_ids)
        self._known_root_ids = current_set
        self._expanded_root_ids = desired & current_set
        for rid in current:
            src_idx = self._model.index_for_root(rid)
            if not src_idx.isValid():
                continue
            proxy_idx = self._proxy.mapFromSource(src_idx)
            if not proxy_idx.isValid():
                continue
            if rid in self._expanded_root_ids:
                self._tree.expand(proxy_idx)
            else:
                self._tree.collapse(proxy_idx)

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
            # SP-14 req. 13 — sweep every enabled HF-layout root × destination roots.
            try:
                all_roots = (
                    list(getattr(self._scan, "roots", None) or ())
                    or self._run_roots
                    or discover_roots(self._config)
                )
            except Exception:  # pragma: no cover - discovery never raises
                all_roots = []
            hf_roots: list[Path] = []
            for root in all_roots:
                if not getattr(root, "enabled", True):
                    continue
                layout = getattr(root, "layout", None)
                is_hf = getattr(root, "is_hf_layout", False)
                if not is_hf and layout is not None:
                    is_hf = getattr(layout, "value", str(layout)) == LayoutKind.HF_HUB.value
                if is_hf and root.path is not None:
                    hf_roots.append(Path(root.path))
            if not hf_roots:
                cache_root, _rule = discover_cache_root(self._config)
                hf_roots = [cache_root]
            actions: list[dict] = []
            for root_path in hf_roots:
                for root in roots:
                    actions.extend(recover_journal(root_path, root))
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

    # ------------------------------------------------------------------ #
    # SP-14 — dynamic tree bar (chips + Add tree + Manage trees)
    # ------------------------------------------------------------------ #
    def _build_tree_bar(self) -> None:
        self.addToolBarBreak(Qt.ToolBarArea.TopToolBarArea)
        self._tb_trees = QToolBar("Trees", self)
        self._tb_trees.setObjectName("treeToolBar")
        self._tb_trees.setMovable(False)
        self.addToolBar(self._tb_trees)

        self._chip_group = QButtonGroup(self)
        self._chip_group.setExclusive(True)

        self._all_chip = QToolButton()
        self._all_chip.setObjectName("chip_all")
        self._all_chip.setText("All trees")
        self._all_chip.setCheckable(True)
        self._all_chip.setChecked(True)
        self._all_chip.setToolTip("Show every cache tree")
        self._all_chip.clicked.connect(lambda _c=False: self._on_chip_clicked(None))
        self._chip_group.addButton(self._all_chip)
        self._tb_trees.addWidget(self._all_chip)

        self._root_chip_widgets: list[QToolButton] = []
        self._root_chip_actions: list = []
        self.root_chips = {}

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._tree_bar_spacer = spacer
        self._spacer_action = self._tb_trees.addWidget(spacer)

        self.btn_add_tree = QToolButton()
        self.btn_add_tree.setObjectName("btn_add_tree")
        self.btn_add_tree.setText("+ Add tree")
        self.btn_add_tree.setToolTip("Add another cache tree (models folder, Unsloth, LM Studio, HF cache)")
        self.btn_add_tree.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.add_tree_menu = QMenu(self.btn_add_tree)
        self.add_tree_actions: dict[RootKind, QAction] = {}
        for kind, label in ADD_TREE_KINDS:
            act = QAction(label, self)
            act.setObjectName(f"act_add_tree_{kind.value}")
            act.triggered.connect(lambda _c=False, k=kind: self._on_add_tree(k))
            self.add_tree_menu.addAction(act)
            self.add_tree_actions[kind] = act
        self.btn_add_tree.setMenu(self.add_tree_menu)
        self._tb_trees.addWidget(self.btn_add_tree)

        self.btn_manage_trees = QToolButton()
        self.btn_manage_trees.setObjectName("btn_manage_trees")
        self.btn_manage_trees.setText("Manage trees…")
        self.btn_manage_trees.setToolTip("Add, remove, enable or edit cache trees")
        self.btn_manage_trees.clicked.connect(self._on_manage_trees)
        self._tb_trees.addWidget(self.btn_manage_trees)

    @property
    def tree_bar(self) -> QToolBar:
        return self._tb_trees

    def _root_defs(self, scan: CacheScan | None) -> list[ModelRoot]:
        if scan is None:
            return []
        if scan.roots:
            return list(scan.roots)
        return [_legacy_root_for(scan)]

    def _rebuild_tree_chips(self, scan: CacheScan | None) -> None:
        """Rebuild the per-root chips on every ``apply_scan`` (SP-14 req. 2)."""
        for btn, action in zip(self._root_chip_widgets, self._root_chip_actions):
            try:
                self._chip_group.removeButton(btn)
                self._tb_trees.removeAction(action)
                btn.setParent(None)
                btn.deleteLater()
            except RuntimeError:  # pragma: no cover - already gone
                pass
        self._root_chip_widgets = []
        self._root_chip_actions = []
        self.root_chips = {}
        for root in self._root_defs(scan):
            btn = self._make_root_chip(root, scan)
            action = self._tb_trees.insertWidget(self._spacer_action, btn)
            self._root_chip_widgets.append(btn)
            self._root_chip_actions.append(action)
            self.root_chips[root.id] = btn
        # a filter pointing at a root that disappeared falls back to All trees
        current = self._proxy.root_filter
        if current is not None and current not in self.root_chips:
            self._proxy.set_root_filter(None)
        self._sync_chip_checked()

    def _make_root_chip(self, root: ModelRoot, scan: CacheScan | None) -> QToolButton:
        count = int(getattr(root, "model_count", 0) or 0)
        if scan is not None and not scan.roots:
            count = len(scan.models)
        kind = root.kind if isinstance(root.kind, RootKind) else RootKind(str(root.kind))
        text = f"{root.display_name} ({count})"
        if root.read_only:
            text += " · RO"
        btn = QToolButton()
        btn.setObjectName(f"chip_root_{root.id}")
        btn.setCheckable(True)
        btn.setText(text)
        btn.setIcon(_kind_dot_icon(kind_color(kind)))
        missing = not bool(root.exists)
        tip_lines = [
            f"{root.display_name}",
            f"Path: {root.path if root.path is not None else '(not set)'}",
            f"Source: {root.source or 'unknown'}",
            f"Models: {count}",
            f"Layout: {getattr(root.layout, 'value', str(root.layout))}",
        ]
        if root.read_only:
            tip_lines.append("READ-ONLY — move/delete/redownload disabled for this tree")
        if missing:
            tip_lines.insert(1, "WARNING: path does not exist")
        for problem in list(getattr(root, "problems", None) or ()):
            if problem not in tip_lines:
                tip_lines.append(f"Problem: {problem}")
        for warning in list(getattr(root, "warnings", None) or ()):
            if warning not in tip_lines:
                tip_lines.append(f"Warning: {warning}")
        btn.setToolTip("\n".join(tip_lines))
        if missing:
            btn.setStyleSheet(f"QToolButton {{ color: {GREY}; }}")
        btn.clicked.connect(lambda _c=False, rid=root.id: self._on_chip_clicked(rid))
        self._chip_group.addButton(btn)
        return btn

    def _on_chip_clicked(self, root_id: str | None) -> None:
        self._proxy.set_root_filter(root_id)
        self._sync_chip_checked()

    def _sync_chip_checked(self) -> None:
        current = self._proxy.root_filter
        self._all_chip.setChecked(current is None)
        for rid, btn in self.root_chips.items():
            btn.setChecked(rid == current)

    def _focus_chip(self, root_id: str) -> None:
        btn = self.root_chips.get(root_id)
        if btn is not None:
            self._on_chip_clicked(root_id)
            btn.setFocus()

    # -- + Add tree -------------------------------------------------------- #
    def _on_add_tree(self, kind: RootKind) -> None:
        from PySide6.QtWidgets import QFileDialog

        kind = kind if isinstance(kind, RootKind) else RootKind(str(kind))
        title = dict(ADD_TREE_KINDS).get(kind, "Add tree")
        start = str(Path.home())
        picked = QFileDialog.getExistingDirectory(self, title.rstrip("…"), start)
        if picked:
            self.add_root(kind, picked)

    def add_root(self, kind: RootKind, path) -> bool:
        """Add a cache tree from the UI (SP-14 req. 2): persist + rescan."""
        kind = kind if isinstance(kind, RootKind) else RootKind(str(kind))
        if path is None or not str(path).strip():
            return False
        try:
            norm = normalize_root_path(str(path).strip())
            key = str(norm.resolve(strict=False)) if norm.exists() else str(norm)
        except (OSError, ValueError, RuntimeError):
            norm = Path(str(path))
            key = str(norm)
        # duplicate check against the current trees (realpath based)
        existing_roots = self._root_defs(self._scan)
        if not existing_roots:
            try:
                existing_roots = discover_roots(self._config)
            except Exception:  # pragma: no cover - discovery never raises
                existing_roots = []
        for root in existing_roots:
            if root.path is None:
                continue
            try:
                rkey = str(root.path.resolve(strict=False)) if root.path.exists() else str(root.path)
            except (OSError, ValueError, RuntimeError):
                rkey = str(root.path)
            if rkey == key:
                self.statusBar().showMessage("Tree already added", 6000)
                self._focus_chip(root.id)
                return False
        # persist into the config (overrides for the primary/Unsloth/LM Studio,
        # extra_roots otherwise)
        added = False
        if kind is RootKind.HF_CACHE:
            self._config.cache_root_override = str(norm)
            added = True
        elif kind is RootKind.UNSLOTH and not str(self._config.unsloth_models_path or "").strip():
            self._config.unsloth_models_path = str(norm)
            added = True
        elif kind is RootKind.LMSTUDIO and not str(self._config.lmstudio_models_path or "").strip():
            self._config.lmstudio_models_path = str(norm)
            added = True
        else:
            entries = list(self._config.extra_roots or [])
            entries.append({"kind": kind.value, "path": str(norm), "label": "", "enabled": True})
            self._config.extra_roots = entries
            added = True
        # un-hide the root if it was previously hidden
        disabled = [x for x in (self._config.disabled_root_ids or []) if isinstance(x, str)]
        if disabled:
            try:
                from ..roots import root_id_for

                rid = root_id_for(kind, norm)
            except Exception:  # pragma: no cover - defensive
                rid = ""
            if rid and rid in disabled:
                disabled = [x for x in disabled if x != rid]
                self._config.disabled_root_ids = disabled
        if not added:
            return False
        self._persist()
        self.start_scan()
        return True

    def _on_manage_trees(self) -> None:
        dlg = RootsDialog(self._config, save_path=self._config_path, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.apply_config()

    # -- root context menu (SP-14 req. 3) ---------------------------------- #
    def _on_tree_context_menu(self, pos) -> None:
        idx = self._tree.indexAt(pos)
        if not idx.isValid():
            return
        src_idx = self._proxy.mapToSource(idx)
        node = self._model.node_for(src_idx)
        if not isinstance(node, RootNode):
            return
        menu = self.build_root_context_menu(node.root)
        menu.exec(self._tree.viewport().mapToGlobal(pos))

    def _root_override_field(self, root: ModelRoot) -> str | None:
        source = root.source or ""
        kind = root.kind if isinstance(root.kind, RootKind) else RootKind(str(root.kind))
        if source.startswith("override:"):
            return source.split(":", 1)[1]
        if kind is RootKind.HF_CACHE and source == "config_override":
            return "cache_root_override"
        if kind is RootKind.UNSLOTH:
            return "unsloth_models_path"
        if kind is RootKind.LMSTUDIO:
            return "lmstudio_models_path"
        if kind is RootKind.HF_CACHE:
            return "cache_root_override"
        return None

    def _root_is_user_configured(self, root: ModelRoot) -> bool:
        if root.user_defined:
            return True
        return self._root_override_field(root) is not None and root.kind in (
            RootKind.HF_CACHE,
            RootKind.UNSLOTH,
            RootKind.LMSTUDIO,
        ) and (root.source or "").startswith(("override:", "config_override"))

    def build_root_context_menu(self, root: ModelRoot) -> QMenu:
        """Build (but never exec) the context menu for a root row (testable)."""
        menu = QMenu(self)
        menu.act_rescan = menu.addAction("Rescan")
        menu.act_rescan.triggered.connect(lambda _c=False, r=root: self._ctx_rescan_root(r))
        menu.act_copy = menu.addAction("Copy path")
        menu.act_copy.triggered.connect(lambda _c=False, r=root: self._ctx_copy_root_path(r))
        menu.act_edit = menu.addAction("Edit path…")
        menu.act_edit.triggered.connect(lambda _c=False, r=root: self._ctx_edit_root_path(r))
        disabled_ids = set(self._config.disabled_root_ids or [])
        if self._root_is_user_configured(root):
            remove_text = "Remove tree"
        elif root.id in disabled_ids:
            remove_text = "Show tree"
        else:
            remove_text = "Hide tree"
        menu.act_remove = menu.addAction(remove_text)
        menu.act_remove.triggered.connect(lambda _c=False, r=root: self._ctx_remove_or_hide_root(r))
        return menu

    def _ctx_rescan_root(self, root: ModelRoot) -> None:
        self.start_scan()

    def _ctx_copy_root_path(self, root: ModelRoot) -> None:
        text = str(root.path) if root.path is not None else ""
        try:
            QApplication.clipboard().setText(text)
        except Exception:  # pragma: no cover - offscreen clipboard may be absent
            pass
        self.statusBar().showMessage(f"Copied path: {text}", 5000)

    def _set_root_path_in_config(self, root: ModelRoot, new_path: str) -> bool:
        """Persist an edited root path into the config (overrides / extra_roots)."""
        try:
            norm = normalize_root_path(str(new_path).strip())
        except (OSError, ValueError, RuntimeError):
            norm = Path(str(new_path).strip())
        field = self._root_override_field(root)
        # user extra root (not an override) → rewrite its extra_roots entry
        if root.user_defined and (root.source or "") == "user":
            entries = list(self._config.extra_roots or [])
            kind = root.kind if isinstance(root.kind, RootKind) else RootKind(str(root.kind))
            old_key = self._path_key(root.path)
            changed = False
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if str(entry.get("kind")) == kind.value and self._path_key(entry.get("path")) == old_key:
                    entry["path"] = str(norm)
                    changed = True
                    break
            if not changed:
                entries.append({"kind": kind.value, "path": str(norm), "label": root.label or "", "enabled": True})
            self._config.extra_roots = entries
            return True
        if field is None:
            return False
        setattr(self._config, field, str(norm))
        return True

    @staticmethod
    def _path_key(value) -> str:
        if value is None or not str(value).strip():
            return ""
        try:
            return str(normalize_root_path(str(value).strip())).lower()
        except (OSError, ValueError, RuntimeError):
            return str(value).strip().lower()

    def _ctx_edit_root_path(self, root: ModelRoot) -> None:
        from PySide6.QtWidgets import QFileDialog

        start = str(root.path) if root.path is not None else str(Path.home())
        picked = QFileDialog.getExistingDirectory(self, "Choose folder", start)
        if not picked:
            return
        if not self._set_root_path_in_config(root, picked):
            self.statusBar().showMessage(
                f"Cannot edit the path of {root.display_name} (auto-detected tree).", 8000
            )
            return
        self._persist()
        self.start_scan()

    def _ctx_remove_or_hide_root(self, root: ModelRoot) -> None:
        if self._root_is_user_configured(root):
            if root.user_defined and (root.source or "") == "user":
                entries = list(self._config.extra_roots or [])
                kind = root.kind if isinstance(root.kind, RootKind) else RootKind(str(root.kind))
                old_key = self._path_key(root.path)
                self._config.extra_roots = [
                    e for e in entries
                    if not (
                        isinstance(e, dict)
                        and str(e.get("kind")) == kind.value
                        and self._path_key(e.get("path")) == old_key
                    )
                ]
            else:
                field = self._root_override_field(root)
                if field is not None:
                    setattr(self._config, field, None)
        else:
            disabled = [x for x in (self._config.disabled_root_ids or []) if isinstance(x, str)]
            if root.id in disabled:
                disabled = [x for x in disabled if x != root.id]   # Show tree
            else:
                disabled.append(root.id)                           # Hide tree
            self._config.disabled_root_ids = disabled
        self._persist()
        self.start_scan()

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
        if self._run_roots is not None:
            worker = self._runner.submit_scan(None, self._config, roots=self._run_roots)
        else:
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
            # SP-14 req. 1 — synchronous multi-root scan over every discovered tree
            # (the async application path is ``_start_scan`` → ScanWorker).
            scan = scan_roots(self._run_roots, config=self._config)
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

    # -- SP-14: per-root helpers ------------------------------------------- #
    def _root_for(self, model: ModelEntry) -> ModelRoot | None:
        if self._scan is None:
            return None
        try:
            return root_for_model(self._scan, model)
        except Exception:  # pragma: no cover - defensive
            return None

    def _model_writable(self, model: ModelEntry) -> bool:
        """True when neither the model nor its root is read-only (legacy fallback)."""
        if bool(getattr(model, "read_only", False)):
            return False
        root = self._root_for(model)
        if root is not None:
            return not bool(root.read_only)
        if self._scan is not None and not getattr(self._scan, "roots", None):
            return not bool(self._scan.read_only)
        return True

    def _redownload_eligible(self, model: ModelEntry) -> bool:
        """SP-14 req. 6/12: checked PARTIAL/ABORTED on a writable HF-layout root."""
        if not _is_incomplete_or_aborted(model):
            return False
        if not self._model_writable(model):
            return False
        root = self._root_for(model)
        if root is not None:
            return bool(getattr(root, "is_hf_layout", False)) or (
                getattr(getattr(root, "layout", None), "value", str(getattr(root, "layout", "")))
                == LayoutKind.HF_HUB.value
            )
        layout = getattr(model, "layout", LayoutKind.HF_HUB)
        return getattr(layout, "value", str(layout)) == LayoutKind.HF_HUB.value

    def _group_models_by_root(
        self, models: list[ModelEntry]
    ) -> list[tuple[ModelRoot | None, list[ModelEntry]]]:
        """Group ``models`` by owning root in ``scan.roots`` order (legacy last)."""
        groups: dict[str, list[ModelEntry]] = {}
        roots_by_id: dict[str, ModelRoot] = {}
        order: list[str] = []
        for root in list(getattr(self._scan, "roots", None) or ()):
            roots_by_id[root.id] = root
            order.append(root.id)
            groups.setdefault(root.id, [])
        for m in models:
            root = self._root_for(m)
            rid = root.id if root is not None else ""
            if rid not in groups:
                groups[rid] = []
                order.append(rid)
                if root is not None:
                    roots_by_id[rid] = root
            groups[rid].append(m)
        out: list[tuple[ModelRoot | None, list[ModelEntry]]] = []
        for rid in order:
            if groups.get(rid):
                out.append((roots_by_id.get(rid), groups[rid]))
        return out

    def _update_action_states(self) -> None:
        """req. 5 — enabling driven by the *checked* models, not view selection.

        SP-07 req. 10 gates every action off while a worker runs.  SP-14 req. 6
        gates per root: Move/Delete need ≥1 checked model on a writable root;
        Redownload additionally needs an HF-layout root (folder roots have no
        ``.incomplete`` protocol).  Legacy single-root ``scan.read_only`` stays
        as the fallback when a scan carries no roots.
        """
        blocked = self._runner.busy
        checked = self.checked_models()
        writable = [m for m in checked if self._model_writable(m)]
        has_writable = bool(writable) and not blocked
        any_redownload = (not blocked) and any(
            self._redownload_eligible(m) for m in checked
        )
        self.act_rescan.setEnabled(not blocked)
        self.act_redownload.setEnabled(any_redownload)
        for act in (self.act_move_hot, self.act_move_cold, self.act_move_elsewhere):
            act.setEnabled(has_writable)
        self.act_delete.setEnabled(has_writable)

    def _refresh_status_labels(self) -> None:
        scan = self._scan
        if scan is None:
            self.lbl_summary.setText("")
            self.lbl_states.setText("")
            self.lbl_scanned.setText("not scanned")
            self._update_root_label()
            return
        if self._any_read_only(scan):
            # SP-10/SP-14 — destructive actions are disabled for RO roots; say why.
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

    @staticmethod
    def _any_read_only(scan: CacheScan | None) -> bool:
        if scan is None:
            return False
        roots = list(getattr(scan, "roots", None) or ())
        if roots:
            return any(bool(r.read_only) for r in roots)
        return bool(scan.read_only)

    def _update_root_label(self) -> None:
        scan = self._scan
        roots = self._root_defs(scan) if scan is not None else []
        if scan is None or (not scan.cache_root and not roots):
            self.lbl_root.setText("cache root: not scanned yet")
            self.lbl_root.setToolTip("")
            return
        primary = scan.cache_root
        if not primary:
            primary = next((r.path for r in roots if r.path is not None), None)
        full = str(primary) if primary is not None else "(no cache root)"
        n = max(1, len(roots))
        ro_any = self._any_read_only(scan)
        tree_word = "tree" if n == 1 else "trees"
        display = f"{n} {tree_word} · {full}"
        if ro_any and n == 1:
            display += " (READ-ONLY)"
        fm = QFontMetrics(self.lbl_root.font())
        elided = fm.elidedText(display, Qt.TextElideMode.ElideMiddle, ROOT_LABEL_MAX_WIDTH)
        self.lbl_root.setText(elided)
        lines: list[str] = []
        if scan.cache_root:
            lines.append(f"Cache root: {scan.cache_root}")
        if scan.real_root and str(scan.real_root) != str(scan.cache_root):
            lines.append(f"Real path: {scan.real_root}")
        lines.append(f"Discovery rule: {scan.source or 'unknown'}")
        if len(roots) > 1 or scan.roots:
            lines.append(f"Trees ({n}):")
            for r in roots:
                bits = [
                    f"  • {r.display_name}: {r.path if r.path is not None else '(not set)'}",
                    f"{int(getattr(r, 'model_count', 0) or 0)} model(s)",
                    f"rule {r.source or 'unknown'}",
                ]
                if r.read_only:
                    bits.append("READ-ONLY")
                if not r.exists:
                    bits.append("missing")
                lines.append(" — ".join(bits))
                for problem in list(getattr(r, "problems", None) or ()):
                    lines.append(f"      problem: {problem}")
                for warning in list(getattr(r, "warnings", None) or ()):
                    lines.append(f"      warning: {warning}")
        if ro_any:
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
        if not any(self._model_writable(m) for m in checked):
            self.statusBar().showMessage(READ_ONLY_ACTION_MESSAGE, 8000)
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
        dlg = MoveDialog(checked, self._config, preset=preset, parent=self, scan=self._scan)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._on_move(dlg.build_request())

    def _on_move(self, request) -> None:
        """SP-08 req. 16 + SP-14 req. 14 — run a confirmed :class:`MoveRequest`.

        Emits ``moveRequested``, then submits ONE operation that walks the
        models sequentially **grouped by root** (each with its own preflight +
        execute so PRUNE refcounts are recomputed from disk).  Read-only roots'
        models are never silently skipped: if nothing is writable the status
        line explains why and no worker starts; otherwise they are counted as
        skipped warnings.  Progress messages carry the root label.
        """
        self.moveRequested.emit(request)
        models = list(getattr(request, "models", None) or [])
        dest_root = getattr(request, "dest_root", None)
        if not models or dest_root is None:
            self.statusBar().showMessage("Move aborted: no destination selected.", 8000)
            return
        style = getattr(request, "style", MoveStyle.SYMLINK)
        dest_path = Path(dest_root)

        work: list[tuple[ModelRoot | None, list[ModelEntry]]] = []
        blocked: list[ModelEntry] = []
        for root, group in self._group_models_by_root(models):
            writable = [m for m in group if self._model_writable(m)]
            if writable:
                work.append((root, writable))
            blocked.extend(m for m in group if not self._model_writable(m))
        if not work:
            self.statusBar().showMessage(READ_ONLY_ACTION_MESSAGE, 8000)
            return

        def run_batch(reporter, token) -> MoveBatchResult:
            results = []
            t0 = time.perf_counter()
            for root, group in work:
                label = root.display_name if root is not None else "cache"
                for m in group:
                    token.raise_if_cancelled()   # between models (engine checks per chunk/file)
                    plan = preflight_move(m, dest_path, style, self._scan, self._config)

                    def _rep(done, total, msg, _label=label):
                        if reporter is not None:
                            reporter(done, total, f"{_label}: {msg}")

                    results.append(execute_move(plan, progress=_rep, cancel=token))
            warnings = [w for r in results for w in r.warnings]
            if blocked:
                warnings.append(f"{len(blocked)} read-only model(s) skipped")
            return MoveBatchResult(
                models_moved=len(results),
                moved_bytes=sum(r.moved_bytes for r in results),
                duration_s=time.perf_counter() - t0,
                warnings=warnings,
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
        if not any(self._model_writable(m) for m in checked):
            self.statusBar().showMessage(READ_ONLY_ACTION_MESSAGE, 8000)
            return
        dlg = DeleteDialog(checked, parent=self, scan=self._scan)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._on_delete(dlg.build_request())

    def _on_delete(self, request) -> None:
        """SP-09 + SP-14 req. 14 — run a double-confirmed :class:`DeleteRequest`.

        Emits ``deleteRequested``, then submits ONE operation that groups the
        models by root and, per group, builds a fresh :func:`plan_delete` with
        that root's path as ``cache_root`` (per-root path authorisation) and
        runs :func:`execute_delete` with the request's ``confirmed`` flag — the
        hard gate: a False flag raises ``DeleteNotConfirmed`` → error box,
        nothing deleted.  Read-only groups are blocked and *reported* (never
        silently skipped).  Success: aggregated :class:`DeleteBatchResult`,
        status line ``Deleted N models, X freed`` and a rescan.
        """
        self.deleteRequested.emit(request)
        models = list(getattr(request, "models", None) or [])
        if not models:
            self.statusBar().showMessage("Delete aborted: no models selected.", 8000)
            return
        delete_targets = set(getattr(request, "delete_targets", None) or ())
        confirmed = bool(getattr(request, "confirmed", False))

        work: list[tuple[ModelRoot | None, list[ModelEntry]]] = []
        blocked_errors: list[str] = []
        for root, group in self._group_models_by_root(models):
            writable = [m for m in group if self._model_writable(m)]
            if writable:
                work.append((root, writable))
            if len(writable) != len(group):
                label = root.display_name if root is not None else "cache"
                blocked_errors.append(
                    f"{label}: read-only tree — {len(group) - len(writable)} model(s) not deleted"
                )
        if not work:
            self.statusBar().showMessage(READ_ONLY_ACTION_MESSAGE, 8000)
            return

        def run_delete(reporter, token) -> DeleteBatchResult:
            batch = DeleteBatchResult(errors=list(blocked_errors))
            t0 = time.perf_counter()
            for root, group in work:
                token.raise_if_cancelled()
                label = root.display_name if root is not None else "cache"
                cache_root = None
                if root is not None and root.path is not None:
                    cache_root = root.path
                elif self._scan is not None:
                    cache_root = self._scan.cache_root
                plan = plan_delete(
                    group, include_target=False,
                    delete_targets=delete_targets, cache_root=cache_root,
                )

                def _rep(done, total, msg, _label=label):
                    if reporter is not None:
                        reporter(done, total, f"{_label}: {msg}")

                res = execute_delete(plan, confirmed=confirmed, progress=_rep, cancel=token)
                batch.results.append(res)
                batch.deleted_models.extend(res.deleted_models)
                batch.freed_bytes += int(res.freed_bytes)
                batch.removed_blobs.extend(res.removed_blobs)
                batch.kept_shared_blobs.extend(res.kept_shared_blobs)
                batch.warnings.extend(res.warnings)
                batch.errors.extend(res.errors)
            batch.duration_s = time.perf_counter() - t0
            return batch

        def after(result: object) -> None:
            res = result if isinstance(result, DeleteBatchResult) else DeleteBatchResult()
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
        """SP-09 + SP-14 req. 12 — resume checked PARTIAL/ABORTED HF models.

        Only HF-layout roots qualify (folder models have no ``.incomplete``
        protocol); non-HF checked models are skipped with a status note.  The
        eligible models are grouped by root and each group is downloaded into
        that root's path (``redownload_many(ids, root.path)``); the batch is
        aggregated into one :class:`RedownloadBatchResult`.
        """
        checked = [m for m in self.checked_models() if _is_incomplete_or_aborted(m)]
        if not checked:
            return
        eligible = [m for m in checked if self._redownload_eligible(m)]
        skipped = len(checked) - len(eligible)
        if not eligible:
            self.statusBar().showMessage(REDOWNLOAD_HF_ONLY_MESSAGE, 8000)
            return
        ids = [m.repo_id for m in eligible]
        self.redownloadRequested.emit(ids)
        groups = self._group_models_by_root(eligible)
        if self._scan is None or (self._scan.cache_root is None and not groups):
            self.statusBar().showMessage("Redownload aborted: no cache root.", 8000)
            return

        def run_batch(reporter, token) -> RedownloadBatchResult:
            batch = RedownloadBatchResult()
            t0 = time.perf_counter()
            for root, group in groups:
                token.raise_if_cancelled()
                label = root.display_name if root is not None else "cache"
                cache_dir = None
                if root is not None and root.path is not None:
                    cache_dir = root.path
                elif self._scan is not None:
                    cache_dir = self._scan.cache_root
                if cache_dir is None:
                    batch.errors.append(f"{label}: no cache path")
                    continue

                def _rep(done, total, msg, _label=label):
                    if reporter is not None:
                        reporter(done, total, f"{_label}: {msg}")

                sub = redownload_many(
                    [m.repo_id for m in group], cache_dir,
                    progress=_rep, cancel=token,
                )
                batch.results.extend(sub.results)
                batch.models_downloaded += int(sub.models_downloaded)
                batch.downloaded_bytes += int(sub.downloaded_bytes)
                batch.errors.extend(sub.errors)
            batch.duration_s = time.perf_counter() - t0
            return batch

        def after(result: object) -> None:
            batch = result if isinstance(result, RedownloadBatchResult) else None
            n = int(getattr(batch, "models_downloaded", 0))
            msg = (
                f"Redownloaded {n} model{'' if n == 1 else 's'}, "
                f"{format_bytes(int(getattr(batch, 'downloaded_bytes', 0)))} in "
                f"{float(getattr(batch, 'duration_s', 0.0)):.1f} s"
            )
            if skipped:
                msg += f" · {skipped} skipped (non-HF/read-only)"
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
