"""Dialogs for HF Cache Analyst (SP-06).

Settings, Move, two-step Delete, About and Problems dialogs.  All of them are
constructible offscreen and keep their *result builders* (``build_request()``,
``apply_to_config()``, ``validation_issues()``) free of any modal ``exec()`` so
the test suite can drive them without a display (req. 15).

Provisional request types
-------------------------
``MoveRequest`` / ``DeleteRequest`` are defined here (not in ``models.py``)
until SP-08/SP-09 deliver ``operations.py``, which may formalise or migrate
them next to the real ``MovePlan`` / ``DeletePlan``.  The dialogs never move
or delete anything themselves — they only *describe* the confirmed intent.

No emoji anywhere (SP-05 policy): radio labels are plain text; the spec's
fire/snowflake decorations are dropped deliberately.
"""
from __future__ import annotations

import copy
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QGroupBox,
    QHeaderView,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QRadioButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..config import EXTRA_ROOT_KINDS, Config
from ..models import CacheScan, LayoutKind, ModelEntry, ModelRoot, MoveStyle, RootKind, root_for_model
from ..roots import discover_roots, make_root, normalize_root_path, validate_roots
from .delegates import KIND_LABELS

__all__ = [
    "MoveRequest",
    "DeleteRequest",
    "RootRow",
    "SettingsDialog",
    "RootsDialog",
    "MoveDialog",
    "DeleteDialog",
    "AboutDialog",
    "ProblemsDialog",
    "gib_str",
]

#: safety margin for the free-space check (req. 12: OK needs free >= 1.05x size)
FREE_SPACE_MARGIN = 1.05


def gib_str(n: float) -> str:
    """Human gigabytes, one decimal — ``gib_str(3 * 2**30) == "3.0 GiB"``."""
    return f"{n / 2 ** 30:.1f} GiB"


# --------------------------------------------------------------------------- #
# SP-14 — root-label helpers for multi-root Move/Delete dialogs
# --------------------------------------------------------------------------- #
def _root_label_for(model: ModelEntry, scan: CacheScan | None = None) -> str:
    """Human root label for ``model`` (``""`` for single legacy/unknown roots)."""
    root = root_for_model(scan, model) if scan is not None else None
    if root is not None:
        return root.display_name
    if scan is not None and not getattr(scan, "roots", None):
        return ""                      # legacy single-root scan — unchanged rendering
    kind = getattr(model, "root_kind", RootKind.HF_CACHE)
    kind_value = getattr(kind, "value", str(kind))
    if getattr(model, "root_id", "") or kind_value != RootKind.HF_CACHE.value:
        return KIND_LABELS.get(kind, str(kind_value))
    return ""


def _model_display_names(
    models: list[ModelEntry], scan: CacheScan | None = None
) -> tuple[list[str], bool]:
    """``(display_names, multi_root)`` — root-prefixed only when >1 root."""
    labels = [_root_label_for(m, scan) for m in models]
    distinct = {lbl for lbl in labels if lbl}
    multi = len(distinct) > 1 or (
        len(distinct) == 1 and any(not lbl for lbl in labels)
    )
    names: list[str] = []
    for m, lbl in zip(models, labels):
        if multi and lbl:
            names.append(f"{lbl}: {m.repo_id}")
        else:
            names.append(m.repo_id)
    return names, multi


# --------------------------------------------------------------------------- #
# Request objects (provisional — see module docstring; SP-08/SP-09 may move them)
# --------------------------------------------------------------------------- #
@dataclass
class MoveRequest:
    """A confirmed move intent: *models* to ``dest_root`` in the given *style*.

    Consumed by SP-08's move engine (via ``preflight_move``); nothing here
    touches the filesystem.
    """

    models: list[ModelEntry] = field(default_factory=list)
    dest_root: Path | None = None
    style: MoveStyle = MoveStyle.SYMLINK


@dataclass
class DeleteRequest:
    """A double-confirmed delete intent (req. 13).

    ``models`` are the confirmed models; ``delete_targets`` holds the repo ids
    of ``external_symlink`` models for which the user chose *Unlink + delete
    target data* (the rest default to *unlink only*).  SP-09's
    ``plan_delete(models, include_target=...)`` consumes this set.
    """

    models: list[ModelEntry] = field(default_factory=list)
    delete_targets: set[str] = field(default_factory=set)
    confirmed: bool = False


# --------------------------------------------------------------------------- #
# small builder helpers
# --------------------------------------------------------------------------- #
def _make_path_row(placeholder: str = "") -> tuple[QWidget, QLineEdit, QPushButton, QPushButton]:
    """``(row_widget, line_edit, browse_button, clear_button)`` laid out horizontally."""
    row = QWidget()
    lay = QHBoxLayout(row)
    lay.setContentsMargins(0, 0, 0, 0)
    edit = QLineEdit()
    edit.setPlaceholderText(placeholder)
    browse = QPushButton("Browse…")
    clear = QPushButton("Clear")
    lay.addWidget(edit, 1)
    lay.addWidget(browse)
    lay.addWidget(clear)
    return row, edit, browse, clear


# --------------------------------------------------------------------------- #
# SettingsDialog (req. 11)
# --------------------------------------------------------------------------- #
class SettingsDialog(QDialog):
    """Cache root override + Hot/Cold paths with live ``config.validate()`` output."""

    READONLY_NOTE = (
        "Note: models on read-only mounts cannot be moved or deleted — the "
        "corresponding actions stay disabled."
    )

    def __init__(
        self,
        config: Config,
        *,
        save_path: Path | str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(560)
        self._config = config
        self._save_path = Path(save_path) if save_path is not None else None

        form = QFormLayout(self)

        row, self.edit_cache_root, browse_root, clear_root = _make_path_row("/home/you/.cache/huggingface/hub")
        form.addRow("HF cache root override", row)
        row, self.edit_hot, browse_hot, clear_hot = _make_path_row("/mnt/nvme-hot")
        form.addRow("Hot storage path", row)
        row, self.edit_cold, browse_cold, clear_cold = _make_path_row("/mnt/hdd-cold")
        form.addRow("Cold storage path", row)

        browse_root.clicked.connect(lambda: self._browse(self.edit_cache_root))
        browse_hot.clicked.connect(lambda: self._browse(self.edit_hot))
        browse_cold.clicked.connect(lambda: self._browse(self.edit_cold))
        clear_root.clicked.connect(lambda: self.edit_cache_root.clear())
        clear_hot.clicked.connect(lambda: self.edit_hot.clear())
        clear_cold.clicked.connect(lambda: self.edit_cold.clear())

        # the validation widgets must exist BEFORE any textChanged wiring —
        # populating the edits below (or a fast typist) revalidates live
        self.validation_label = QLabel("")
        self.validation_label.setWordWrap(True)
        self.validation_label.setStyleSheet("color: #F39C12;")  # amber (delegates.AMBER)
        form.addRow(self.validation_label)

        note = QLabel(self.READONLY_NOTE)
        note.setWordWrap(True)
        note.setStyleSheet("color: #7F8C8D;")
        form.addRow(note)

        # SP-14 req. 7 — Cache Trees… opens RootsDialog (existing fields untouched)
        self.btn_cache_trees = QPushButton("Cache Trees…")
        self.btn_cache_trees.setObjectName("btnCacheTrees")
        self.btn_cache_trees.setToolTip("Manage the cache trees shown in the main window")
        self.btn_cache_trees.clicked.connect(self._open_roots_dialog)
        form.addRow("Cache trees", self.btn_cache_trees)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        self.ok_button = self.button_box.button(QDialogButtonBox.StandardButton.Ok)
        self.cancel_button = self.button_box.button(QDialogButtonBox.StandardButton.Cancel)
        self.button_box.accepted.connect(self._on_ok)
        self.button_box.rejected.connect(self.reject)
        form.addRow(self.button_box)

        # populate from config first (no listeners yet), then wire live revalidation
        self.edit_cache_root.setText(config.cache_root_override or "")
        self.edit_hot.setText(config.hot_storage_path or "")
        self.edit_cold.setText(config.cold_storage_path or "")
        for edit in (self.edit_cache_root, self.edit_hot, self.edit_cold):
            edit.textChanged.connect(self._revalidate)

        self._revalidate()

    # -- helpers ----------------------------------------------------------- #
    def _browse(self, edit: QLineEdit) -> None:
        start = edit.text().strip() or str(Path.home())
        picked = QFileDialog.getExistingDirectory(self, "Choose directory", start)
        if picked:
            edit.setText(picked)

    def _open_roots_dialog(self) -> None:
        """SP-14 — open :class:`RootsDialog` (overridable in tests)."""
        dlg = RootsDialog(self._config, save_path=self._save_path, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._revalidate()

    # -- pure builders (req. 15) -------------------------------------------- #
    def _candidate_config(self) -> Config:
        """Copy of the config with the dialog's field values applied (unsaved)."""
        cand = copy.copy(self._config)

        def value_or_none(text: str) -> str | None:
            t = text.strip()
            return t if t else None

        cand.cache_root_override = value_or_none(self.edit_cache_root.text())
        cand.hot_storage_path = value_or_none(self.edit_hot.text())
        cand.cold_storage_path = value_or_none(self.edit_cold.text())
        return cand

    def validation_issues(self) -> list[str]:
        """Problems with the *current field values* (fresh ``validate()`` run)."""
        return self._candidate_config().validate()

    def apply_to_config(self) -> Config:
        """Write the dialog's fields into ``self._config`` — no save, no close."""
        applied = self._candidate_config()
        self._config.cache_root_override = applied.cache_root_override
        self._config.hot_storage_path = applied.hot_storage_path
        self._config.cold_storage_path = applied.cold_storage_path
        return self._config

    def _revalidate(self) -> None:
        issues = self.validation_issues()
        if not issues:
            self.validation_label.setText("Settings look good.")
        else:
            self.validation_label.setText("\n".join(f"• {i}" for i in issues))

    # -- ok / error ---------------------------------------------------------- #
    def _on_ok(self) -> None:
        self.apply_to_config()
        try:
            self._config.save(self._save_path)
        except OSError as exc:
            self._show_error(f"Settings could not be saved:\n{exc}")
            return  # dialog stays open so nothing is lost
        self.accept()

    def _show_error(self, text: str) -> None:
        """Overridable (risk note): tests must never hit a real message box."""
        from PySide6.QtWidgets import QMessageBox

        QMessageBox.critical(self, "HF Cache Analyst", text)


# --------------------------------------------------------------------------- #
# MoveDialog (req. 12)
# --------------------------------------------------------------------------- #
class MoveDialog(QDialog):
    """Destination + style picker for a batch move; returns :class:`MoveRequest`.

    The summary line is exactly ``N models, X GiB to copy, free space on
    destination: Y GiB`` (or an explicit reason why OK stays disabled).  OK is
    enabled only when the destination exists and has at least
    ``FREE_SPACE_MARGIN × total logical size`` bytes free — *copy estimate* is
    the sum of ``size_logical`` (the conservative upper bound of reachable data;
    SP-08's preflight does the authoritative accounting).
    """

    def __init__(
        self,
        models: list[ModelEntry],
        config: Config,
        *,
        preset: str | None = None,
        parent: QWidget | None = None,
        scan: CacheScan | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Move models")
        self.setMinimumWidth(520)
        self._models = list(models)
        self._config = config
        self._scan = scan
        self.display_names, self.multi_root = _model_display_names(self._models, scan)

        lay = QVBoxLayout(self)
        lay.addWidget(QLabel(f"{len(self._models)} model(s) selected:"))
        names = QListWidget()
        names.setFixedHeight(min(160, 28 + 24 * len(self._models)))
        for name in self.display_names[:50]:
            names.addItem(name)
        if len(self._models) > 50:
            names.addItem(f"… and {len(self._models) - 50} more")
        lay.addWidget(names)

        # -- destination ---------------------------------------------------- #
        dest_group = QButtonGroup(self)
        self.rb_hot = QRadioButton("Hot")
        self.rb_cold = QRadioButton("Cold")
        self.rb_elsewhere = QRadioButton("Elsewhere…")
        for i, rb in enumerate((self.rb_hot, self.rb_cold, self.rb_elsewhere), start=1):
            dest_group.addButton(rb, i)
        row = QHBoxLayout()
        row.addWidget(self.rb_hot)
        row.addWidget(self.rb_cold)
        row.addWidget(self.rb_elsewhere)
        lay.addLayout(row)

        elsewhere_row, self.edit_elsewhere, browse_elsewhere, _clear = _make_path_row("/mnt/target-dir")
        lay.addWidget(elsewhere_row)
        if self._config.last_custom_move_dir:
            self.edit_elsewhere.setText(self._config.last_custom_move_dir)
        browse_elsewhere.clicked.connect(self._browse_elsewhere)

        # -- style ---------------------------------------------------------- #
        self.rb_style_symlink = QRadioButton("Move & Symlink (keep usable)")
        self.rb_style_prune = QRadioButton("Prune & Move (detach)")
        style_group = QButtonGroup(self)
        style_group.addButton(self.rb_style_symlink, 0)
        style_group.addButton(self.rb_style_prune, 1)
        if self._config.default_move_style == MoveStyle.PRUNE:
            self.rb_style_prune.setChecked(True)
        else:
            self.rb_style_symlink.setChecked(True)
        lay.addWidget(QLabel("Move style:"))
        lay.addWidget(self.rb_style_symlink)
        lay.addWidget(self.rb_style_prune)

        # -- summary + buttons ------------------------------------------------#
        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        self.summary_label.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self.summary_label)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        self.ok_button = self.button_box.button(QDialogButtonBox.StandardButton.Ok)
        self.cancel_button = self.button_box.button(QDialogButtonBox.StandardButton.Cancel)
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        lay.addWidget(self.button_box)

        # preset selection: "hot" / "cold" / "elsewhere"; without a usable
        # preset default to the first configured tier, else Elsewhere (empty →
        # OK disabled with an explanatory summary).
        choice = preset if preset in ("hot", "cold", "elsewhere") else None
        if choice is None:
            if config.hot_storage_path:
                choice = "hot"
            elif config.cold_storage_path:
                choice = "cold"
            else:
                choice = "elsewhere"
        {
            "hot": self.rb_hot,
            "cold": self.rb_cold,
            "elsewhere": self.rb_elsewhere,
        }[choice].setChecked(True)

        for rb in (self.rb_hot, self.rb_cold, self.rb_elsewhere):
            rb.toggled.connect(self._refresh)
        self.edit_elsewhere.textChanged.connect(self._refresh)
        self._refresh()

    # -- helpers ----------------------------------------------------------- #
    def _browse_elsewhere(self) -> None:
        start = self.edit_elsewhere.text().strip() or str(Path.home())
        picked = QFileDialog.getExistingDirectory(self, "Choose destination", start)
        if picked:
            self.edit_elsewhere.setText(picked)

    def _configured_root(self, which: str) -> Path | None:
        value = getattr(self._config, f"{which}_storage_path", None)
        if not value or not value.strip():
            return None
        p = Path(value.strip()).expanduser()
        return p.absolute()

    def destination_root(self) -> tuple[Path | None, str | None]:
        """``(root_or_None, reason_if_unusable)`` for the currently picked destination."""
        if self.rb_hot.isChecked():
            root = self._configured_root("hot")
            if root is None:
                return None, "Hot storage path is not configured (File → Settings…)"
        elif self.rb_cold.isChecked():
            root = self._configured_root("cold")
            if root is None:
                return None, "Cold storage path is not configured (File → Settings…)"
        else:
            text = self.edit_elsewhere.text().strip()
            if not text:
                return None, "No destination directory chosen yet."
            root = Path(text).expanduser().absolute()
        if not root.exists():
            return root, f"Destination does not exist: {root}"
        if not root.is_dir():
            return root, f"Destination is not a directory: {root}"
        return root, None

    def total_bytes(self) -> int:
        """Sum of logical sizes across every root — the conservative copy estimate."""
        return sum(m.size_logical for m in self._models)

    # -- pure builder (req. 15) ---------------------------------------------- #
    def build_request(self) -> MoveRequest:
        style = MoveStyle.PRUNE if self.rb_style_prune.isChecked() else MoveStyle.SYMLINK
        root, _reason = self.destination_root()
        return MoveRequest(models=list(self._models), dest_root=root, style=style)

    # -- live summary / OK gating ----------------------------------------------#
    def _refresh(self) -> None:  # noqa: C901 - linear reporting logic, spec-driven strings
        n = len(self._models)
        total = self.total_bytes()
        root, reason = self.destination_root()
        if reason is not None or root is None:
            self.summary_label.setText(f"{n} models — {reason}")
            self.ok_button.setEnabled(False)
            return
        try:
            usage = shutil.disk_usage(str(root))
        except OSError as exc:
            self.summary_label.setText(
                f"{n} models, {gib_str(total)} to copy — cannot read free space of "
                f"{root}: {exc}"
            )
            self.ok_button.setEnabled(False)
            return
        free = usage.free
        need = FREE_SPACE_MARGIN * total
        if free < need:
            self.summary_label.setText(
                f"{n} models, {gib_str(total)} to copy, free space on destination: "
                f"{gib_str(free)} — not enough (need {gib_str(need)})"
            )
            self.ok_button.setEnabled(False)
            return
        # exact req.-12 summary format when everything is fine
        self.summary_label.setText(
            f"{n} models, {gib_str(total)} to copy, "
            f"free space on destination: {gib_str(free)}"
        )
        self.ok_button.setEnabled(True)


# --------------------------------------------------------------------------- #
# DeleteDialog (req. 13) — two steps in one dialog; deletes NOTHING itself
# --------------------------------------------------------------------------- #
class DeleteDialog(QDialog):
    """Step 1: review list + per-external-symlink choice.  Step 2: typed confirmation.

    The dialog only ever *builds* a :class:`DeleteRequest`; execution belongs to
    SP-09's delete engine (which re-checks refcounts and honours ``confirmed``).
    """

    def __init__(
        self,
        models: list[ModelEntry],
        *,
        parent: QWidget | None = None,
        scan: CacheScan | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Delete models")
        self.setMinimumWidth(560)
        self._models = list(models)
        self._scan = scan
        self.display_names, self.multi_root = _model_display_names(self._models, scan)
        #: repo_id -> (unlink_only_radio, delete_target_radio); external-symlink models only
        self._ext_choices: dict[str, tuple[QRadioButton, QRadioButton]] = {}

        lay = QVBoxLayout(self)
        self._stack = QStackedWidget()
        lay.addWidget(self._stack)
        self._stack.addWidget(self._build_review_page())
        self._stack.addWidget(self._build_confirm_page())

        # -- nav buttons (outside the stack so they persist across pages) ----- #
        nav = QHBoxLayout()
        nav.addStretch(1)
        self.btn_continue = QPushButton("Continue")
        self.btn_delete = QPushButton("Delete")
        self.btn_cancel = QPushButton("Cancel")
        nav.addWidget(self.btn_continue)
        nav.addWidget(self.btn_delete)
        nav.addWidget(self.btn_cancel)
        lay.addLayout(nav)

        self.btn_continue.clicked.connect(lambda: self._stack.setCurrentIndex(1))
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_delete.setEnabled(False)
        self.btn_delete.clicked.connect(self._finish)

    # -- page builders --------------------------------------------------------#
    def _build_review_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        ext_models = [m for m in self._models if m.external_symlink]
        reclaim = sum(m.size_exclusive for m in self._models)

        self.reclaim_label = QLabel(
            f"Delete {len(self._models)} model(s)?  Reclaimable now: "
            f"{gib_str(reclaim)} ({reclaim:,} bytes)."

        )
        self.reclaim_label.setWordWrap(True)
        lay.addWidget(self.reclaim_label)

        self.list_models = QListWidget()
        for name in self.display_names:
            self.list_models.addItem(name)
        lay.addWidget(self.list_models)

        note = QLabel(
            "Shared blobs are kept until no other model references them "
            "(refcount-based): deleting a model never destroys data another "
            "model still uses."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #7F8C8D;")
        lay.addWidget(note)

        # SP-14 req. 8 — per-root notes only when they apply (single-root unchanged)
        def _is_folder(m: ModelEntry) -> bool:
            layout = getattr(m, "layout", LayoutKind.HF_HUB)
            value = getattr(layout, "value", str(layout))
            return value != LayoutKind.HF_HUB.value

        if any(_is_folder(m) for m in self._models):
            folder_note = QLabel(
                "Folder-layout models have no shared-blob references: deleting one "
                "removes only its own directory (symlinked model dirs are unlinked)."
            )
            folder_note.setWordWrap(True)
            folder_note.setStyleSheet("color: #7F8C8D;")
            lay.addWidget(folder_note)
        if self.multi_root:
            root_note = QLabel(
                "Models span multiple cache trees: shared-blob refcounts apply per "
                "tree, and each tree is authorised separately."
            )
            root_note.setWordWrap(True)
            root_note.setStyleSheet("color: #7F8C8D;")
            lay.addWidget(root_note)

        if ext_models:
            warn = QLabel(
                "These models live OUTSIDE the cache (symlinks to other storage). "
                "Choose what happens to their target data:"
            )
            warn.setWordWrap(True)
            lay.addWidget(warn)
            for m in ext_models:
                box = QGroupBox(m.repo_id)
                brow = QVBoxLayout(box)
                target = m.real_path or m.path
                if target:
                    detail = QLabel(f"Symlink target: {target}")
                    detail.setWordWrap(True)
                    brow.addWidget(detail)
                rb_unlink = QRadioButton("Unlink only")
                rb_delete = QRadioButton("Unlink + delete target data")
                rb_unlink.setChecked(True)  # default per req. 13
                self._ext_choices[m.repo_id] = (rb_unlink, rb_delete)
                brow.addWidget(rb_unlink)
                brow.addWidget(rb_delete)
                lay.addWidget(box)
        return page

    def _build_confirm_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        warn = QLabel("This cannot be undone.")
        warn.setStyleSheet("color: #E74C3C; font-weight: bold;")  # delegates.RED
        lay.addWidget(warn)

        self.check_understand = QCheckBox("I understand this is permanent")
        lay.addWidget(self.check_understand)

        hint = QLabel('Type DELETE (exact, uppercase) to enable the Delete button:')
        lay.addWidget(hint)
        self.edit_confirm = QLineEdit()
        self.edit_confirm.setPlaceholderText("DELETE")
        lay.addWidget(self.edit_confirm)

        self.check_understand.toggled.connect(self._update_delete_enabled)
        self.edit_confirm.textChanged.connect(self._update_delete_enabled)
        return page

    # -- gating & result --------------------------------------------------------#
    def _confirm_ok(self) -> bool:
        return self.check_understand.isChecked() and self.edit_confirm.text().strip() == "DELETE"

    def _update_delete_enabled(self) -> None:
        self.btn_delete.setEnabled(self._confirm_ok())

    def build_request(self) -> DeleteRequest:
        """Pure builder (req. 15): current page state → :class:`DeleteRequest`."""
        delete_targets = {
            repo_id
            for repo_id, (_unlink, del_target) in self._ext_choices.items()
            if del_target.isChecked()
        }
        return DeleteRequest(
            models=list(self._models),
            delete_targets=delete_targets,
            confirmed=self._confirm_ok(),
        )

    def _finish(self) -> None:
        """Delete button handler — builds the request and accepts (deletes nothing)."""
        if self._confirm_ok():
            self.accept()

    @property
    def current_page(self) -> int:
        return self._stack.currentIndex()


# --------------------------------------------------------------------------- #
# SP-14 — RootsDialog (manage cache trees)
# --------------------------------------------------------------------------- #
_ADDABLE_KINDS = (
    RootKind.HF_CACHE_EXTERNAL,
    RootKind.UNSLOTH,
    RootKind.LMSTUDIO,
    RootKind.MODELS_FOLDER,
)


def _norm_path_key(value) -> str:
    """Stable comparison key for a configured root path (never raises)."""
    if value is None or not str(value).strip():
        return ""
    try:
        return os.path.normcase(str(normalize_root_path(str(value).strip())))
    except (OSError, ValueError, RuntimeError):
        return os.path.normcase(str(value).strip())


@dataclass
class RootRow:
    """One editable cache-tree row inside :class:`RootsDialog`."""

    root: ModelRoot
    kind: RootKind
    user_defined: bool
    override_field: str | None
    extra_index: int | None
    original_path: str
    original_label: str
    enabled_check: QCheckBox
    kind_label: QLabel
    edit_label: QLineEdit
    edit_path: QLineEdit
    btn_browse: QPushButton
    source_label: QLabel
    status_label: QLabel
    btn_remove: QPushButton
    container: QWidget

    @property
    def root_id(self) -> str:
        return self.root.id

    def path_text(self) -> str:
        return self.edit_path.text().strip()

    def label_text(self) -> str:
        return self.edit_label.text().strip()


class RootsDialog(QDialog):
    """Manage cache trees: list/add/remove/enable/browse/override/auto-detect.

    Rows come from :func:`hf_analyst.roots.discover_roots` over the *working*
    config (the dialog keeps private copies until :meth:`apply_to_config`).
    Nothing here writes to the filesystem: :meth:`apply_to_config` only
    updates ``Config`` fields and :meth:`validation_issues` only reads paths
    (``validate_roots``).  OK applies + saves + accepts; the caller rescans.
    """

    def __init__(
        self,
        config: Config,
        *,
        save_path: Path | str | None = None,
        parent: QWidget | None = None,
        home: Path | str | None = None,
        env: dict | None = None,
        mounts=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Cache Trees")
        self.setMinimumWidth(900)
        self._config = config
        self._save_path = Path(save_path) if save_path is not None else None
        self._home = Path(home) if home is not None else None
        self._env = env
        self._mounts = mounts
        # working copies — never written to the config until apply_to_config()
        self._extra_roots: list[dict] = [
            dict(e) for e in (getattr(config, "extra_roots", None) or []) if isinstance(e, dict)
        ]
        self._disabled: list[str] = [
            str(x) for x in (getattr(config, "disabled_root_ids", None) or [])
        ]
        self._auto_roots: bool = bool(getattr(config, "auto_roots", True))
        self._overrides: dict[str, str | None] = {
            "cache_root_override": getattr(config, "cache_root_override", None),
            "unsloth_models_path": getattr(config, "unsloth_models_path", None),
            "lmstudio_models_path": getattr(config, "lmstudio_models_path", None),
        }
        self.rows: list[RootRow] = []

        lay = QVBoxLayout(self)
        header = QHBoxLayout()
        for text, stretch in (("On", 0), ("Kind", 1), ("Label", 2), ("Path", 4),
                              ("Source", 2), ("Status", 2), ("", 0)):
            lbl = QLabel(f"<b>{text}</b>" if text else "")
            if stretch:
                header.addWidget(lbl, stretch)
            else:
                header.addWidget(lbl)
        lay.addLayout(header)

        self.rows_container = QWidget()
        self.rows_layout = QVBoxLayout(self.rows_container)
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(2)
        lay.addWidget(self.rows_container)

        add_row = QHBoxLayout()
        add_row.addWidget(QLabel("Add tree:"))
        self.combo_add_kind = QComboBox()
        self.combo_add_kind.setObjectName("comboAddRootKind")
        for kind in _ADDABLE_KINDS:
            self.combo_add_kind.addItem(KIND_LABELS.get(kind, kind.value), kind.value)
        add_row.addWidget(self.combo_add_kind)
        self.btn_add = QPushButton("Add…")
        self.btn_add.setObjectName("btnAddRoot")
        self.btn_add.clicked.connect(self._on_add_clicked)
        add_row.addWidget(self.btn_add)
        add_row.addStretch(1)
        self.check_auto = QCheckBox("Auto-detect trees")
        self.check_auto.setObjectName("checkAutoRoots")
        self.check_auto.setChecked(self._auto_roots)
        self.check_auto.toggled.connect(self._on_auto_toggled)
        add_row.addWidget(self.check_auto)
        lay.addLayout(add_row)

        self.validation_label = QLabel("")
        self.validation_label.setWordWrap(True)
        self.validation_label.setStyleSheet("color: #F39C12;")
        lay.addWidget(self.validation_label)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        self.ok_button = self.button_box.button(QDialogButtonBox.StandardButton.Ok)
        self.cancel_button = self.button_box.button(QDialogButtonBox.StandardButton.Cancel)
        self.button_box.accepted.connect(self._on_ok)
        self.button_box.rejected.connect(self.reject)
        lay.addWidget(self.button_box)

        self._build_rows()

    # -- working state ------------------------------------------------------- #
    def _working_config(self) -> Config:
        cand = copy.copy(self._config)
        cand.extra_roots = [dict(e) for e in self._extra_roots]
        cand.disabled_root_ids = list(self._disabled)
        cand.auto_roots = bool(self._auto_roots)
        cand.cache_root_override = self._overrides.get("cache_root_override")
        cand.unsloth_models_path = self._overrides.get("unsloth_models_path")
        cand.lmstudio_models_path = self._overrides.get("lmstudio_models_path")
        return cand

    def _status_text(self, root: ModelRoot) -> str:
        p = root.path
        if p is None:
            return "no path"
        try:
            exists = p.exists()
            is_dir = p.is_dir() if exists else False
        except (OSError, ValueError, RuntimeError) as exc:
            return f"error: {exc}"
        if not exists:
            return "missing"
        if not is_dir:
            return "not a dir"
        parts = ["found"]
        if root.read_only:
            parts.append("read-only")
        parts.append(f"{int(getattr(root, 'model_count', 0) or 0)} models")
        return " · ".join(parts)

    def _find_extra_index(self, row: RootRow) -> int | None:
        key = (row.kind.value, _norm_path_key(row.original_path))
        for i, entry in enumerate(self._extra_roots):
            if (
                str(entry.get("kind")) == key[0]
                and _norm_path_key(entry.get("path")) == key[1]
            ):
                return i
        return None

    # -- rows ---------------------------------------------------------------- #
    def _build_rows(self) -> None:
        for old in self.rows:
            old.container.setParent(None)
            old.container.deleteLater()
        self.rows = []
        try:
            discovered = discover_roots(
                self._working_config(), env=self._env, home=self._home, mounts=self._mounts
            )
        except Exception:  # discovery never raises; belt & braces for the dialog
            discovered = []
        for root in discovered:
            self._append_row(root)
        self._revalidate()

    def _append_row(self, root: ModelRoot) -> RootRow:
        kind = root.kind if isinstance(root.kind, RootKind) else RootKind(str(root.kind))
        source = root.source or ""
        override_field: str | None = None
        if source.startswith("override:"):
            override_field = source.split(":", 1)[1]
        elif kind is RootKind.HF_CACHE and source == "config_override":
            override_field = "cache_root_override"
        extra_index = None
        if root.user_defined and source == "user":
            key = (kind.value, _norm_path_key(root.path))
            for i, entry in enumerate(self._extra_roots):
                if (
                    str(entry.get("kind")) == key[0]
                    and _norm_path_key(entry.get("path")) == key[1]
                ):
                    extra_index = i
                    break

        container = QWidget()
        row_lay = QHBoxLayout(container)
        row_lay.setContentsMargins(0, 0, 0, 0)

        enabled_check = QCheckBox()
        enabled_check.setObjectName(f"check_enabled_{root.id}")
        enabled_check.setChecked(bool(root.enabled))
        kind_label = QLabel(KIND_LABELS.get(kind, kind.value))
        edit_label = QLineEdit(root.label or "")
        edit_label.setObjectName(f"edit_label_{root.id}")
        edit_label.setPlaceholderText("optional label")
        edit_path = QLineEdit(str(root.path) if root.path is not None else "")
        edit_path.setObjectName(f"edit_path_{root.id}")
        btn_browse = QPushButton("Browse…")
        btn_browse.setObjectName(f"btn_browse_{root.id}")
        source_label = QLabel(source or "user")
        status_label = QLabel(self._status_text(root))
        btn_remove = QPushButton("Remove")
        btn_remove.setObjectName(f"btn_remove_{root.id}")

        row_lay.addWidget(enabled_check)
        row_lay.addWidget(kind_label, 1)
        row_lay.addWidget(edit_label, 2)
        row_lay.addWidget(edit_path, 4)
        row_lay.addWidget(btn_browse)
        row_lay.addWidget(source_label, 2)
        row_lay.addWidget(status_label, 2)
        row_lay.addWidget(btn_remove)
        self.rows_layout.addWidget(container)

        row = RootRow(
            root=root,
            kind=kind,
            user_defined=bool(root.user_defined),
            override_field=override_field,
            extra_index=extra_index,
            original_path=str(root.path) if root.path is not None else "",
            original_label=root.label or "",
            enabled_check=enabled_check,
            kind_label=kind_label,
            edit_label=edit_label,
            edit_path=edit_path,
            btn_browse=btn_browse,
            source_label=source_label,
            status_label=status_label,
            btn_remove=btn_remove,
            container=container,
        )
        btn_remove.setText(self._row_button_text(row))
        enabled_check.toggled.connect(lambda checked, r=row: self._on_row_enabled(r, checked))
        btn_browse.clicked.connect(lambda _c=False, r=row: self._browse_row(r))
        btn_remove.clicked.connect(lambda _c=False, r=row: self._on_row_button(r))
        edit_path.textChanged.connect(lambda _t: self._revalidate())
        edit_label.textChanged.connect(lambda _t: self._revalidate())
        self.rows.append(row)
        return row

    def _row_button_text(self, row: RootRow) -> str:
        if row.extra_index is not None or row.override_field:
            return "Remove"
        if row.root.id in self._disabled:
            return "Reset"
        return "Remove"

    # -- row actions --------------------------------------------------------- #
    def _on_row_enabled(self, row: RootRow, checked: bool) -> None:
        if row.extra_index is not None:
            idx = self._find_extra_index(row)
            if idx is not None:
                self._extra_roots[idx]["enabled"] = bool(checked)
        else:
            rid = row.root.id
            if checked and rid in self._disabled:
                self._disabled.remove(rid)
            elif not checked and rid not in self._disabled:
                self._disabled.append(rid)
        row.btn_remove.setText(self._row_button_text(row))
        self._revalidate()

    def _browse_row(self, row: RootRow) -> None:
        start = row.path_text() or str(self._home or Path.home())
        picked = QFileDialog.getExistingDirectory(self, "Choose folder", start)
        if picked:
            row.edit_path.setText(picked)

    def _on_row_button(self, row: RootRow) -> None:
        if row.extra_index is not None:
            idx = self._find_extra_index(row)
            if idx is not None:
                self._extra_roots.pop(idx)
        elif row.override_field:
            self._overrides[row.override_field] = None
        else:
            rid = row.root.id
            if rid in self._disabled:
                self._disabled.remove(rid)      # Reset
            else:
                self._disabled.append(rid)      # Remove = Hide tree
        self._build_rows()

    def _on_auto_toggled(self, checked: bool) -> None:
        self._auto_roots = bool(checked)
        self._revalidate()

    def add_row(self, kind, path, label: str = "") -> RootRow | None:
        """Append a user tree row (pure dialog state; apply_to_config persists)."""
        k = kind if isinstance(kind, RootKind) else RootKind(str(kind))
        text = str(path or "").strip()
        if not text:
            return None
        p = normalize_root_path(text)
        if k is RootKind.HF_CACHE:
            self._overrides["cache_root_override"] = str(p)
        elif k.value in EXTRA_ROOT_KINDS:
            self._extra_roots.append(
                {"kind": k.value, "path": str(p), "label": label or "", "enabled": True}
            )
        else:
            return None
        self._build_rows()
        key = (k.value, _norm_path_key(p))
        for row in self.rows:
            if row.kind is k and _norm_path_key(row.original_path) == key[1]:
                return row
        return None

    def _on_add_clicked(self) -> None:
        kind = self.combo_add_kind.currentData() or RootKind.MODELS_FOLDER.value
        start = str(self._home or Path.home())
        picked = QFileDialog.getExistingDirectory(self, "Choose models folder", start)
        if picked:
            self.add_row(kind, picked)

    # -- pure builders ------------------------------------------------------- #
    def validation_issues(self) -> list[str]:
        """Problems with the current dialog rows (missing, duplicates, nested…)."""
        roots: list[ModelRoot] = []
        issues: list[str] = []
        for row in self.rows:
            if not row.enabled_check.isChecked():
                continue
            if row.extra_index is not None and row.kind.value not in EXTRA_ROOT_KINDS:
                issues.append(
                    f"invalid tree kind for {row.root.display_name}: {row.kind.value}"
                )
            # discovery dedupes same-path roots — surface that as a duplicate issue
            for warning in list(getattr(row.root, "warnings", None) or ()):
                if warning.startswith("also detected as"):
                    issues.append(
                        f"duplicate root path: {row.original_path} ({warning})"
                    )
            text = row.edit_path.text().strip()
            path = normalize_root_path(text) if text else None
            try:
                root = make_root(
                    row.kind,
                    path,
                    label=row.label_text(),
                    source="user",
                    enabled=True,
                    user_defined=row.user_defined,
                    mounts=self._mounts,
                )
            except Exception as exc:  # pragma: no cover - make_root never raises
                issues.append(f"{row.kind.value}: {exc}")
                continue
            roots.append(root)
        issues.extend(validate_roots(roots))
        return issues

    def _revalidate(self) -> None:
        issues = self.validation_issues()
        if issues:
            self.validation_label.setText("\n".join(f"• {i}" for i in issues))
        else:
            self.validation_label.setText("All trees look good.")

    def apply_to_config(self) -> list[str]:
        """Write the dialog state into ``self._config`` — no save, no fs writes.

        Returns the validation messages (same as :meth:`validation_issues`).
        """
        issues = self.validation_issues()

        # 1. extra_roots: rewrite from the surviving user rows (keep unknown keys)
        new_extra: list[dict] = []
        for row in self.rows:
            if row.extra_index is None:
                continue
            key = (row.kind.value, _norm_path_key(row.original_path))
            src_entry = None
            for entry in self._extra_roots:
                if (
                    str(entry.get("kind")) == key[0]
                    and _norm_path_key(entry.get("path")) == key[1]
                ):
                    src_entry = dict(entry)
                    break
            if src_entry is None:
                continue
            text = row.edit_path.text().strip()
            src_entry["path"] = str(normalize_root_path(text)) if text else ""
            src_entry["label"] = row.label_text()
            src_entry["enabled"] = bool(row.enabled_check.isChecked())
            new_extra.append(src_entry)
        self._config.extra_roots = new_extra

        # 2. overrides: explicit override rows + edited auto rows
        overrides = dict(self._overrides)
        for row in self.rows:
            text = row.edit_path.text().strip()
            if row.override_field:
                overrides[row.override_field] = text or None
            elif text and text != row.original_path:
                if row.kind is RootKind.UNSLOTH:
                    overrides["unsloth_models_path"] = text
                elif row.kind is RootKind.LMSTUDIO:
                    overrides["lmstudio_models_path"] = text
                elif row.kind is RootKind.HF_CACHE:
                    overrides["cache_root_override"] = text
        self._config.cache_root_override = overrides.get("cache_root_override") or None
        self._config.unsloth_models_path = overrides.get("unsloth_models_path") or None
        self._config.lmstudio_models_path = overrides.get("lmstudio_models_path") or None

        # 3. disabled ids + auto-detect flag
        self._config.disabled_root_ids = list(self._disabled)
        self._config.auto_roots = bool(self.check_auto.isChecked())
        self._auto_roots = self._config.auto_roots
        return issues

    # -- ok / error ---------------------------------------------------------- #
    def _on_ok(self) -> None:
        self.apply_to_config()
        try:
            self._config.save(self._save_path)
        except OSError as exc:
            self._show_error(f"Cache trees could not be saved:\n{exc}")
            return
        self.accept()

    def _show_error(self, text: str) -> None:
        """Overridable (risk note): tests must never hit a real message box."""
        from PySide6.QtWidgets import QMessageBox

        QMessageBox.critical(self, "HF Cache Analyst", text)


# --------------------------------------------------------------------------- #
# AboutDialog / ProblemsDialog
# --------------------------------------------------------------------------- #
class AboutDialog(QDialog):
    """Minimal About page (Help → About)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        from .. import __version__

        self.setWindowTitle("About HF Cache Analyst")
        lay = QVBoxLayout(self)
        self.label_body = QLabel(
            "<b>HF Cache Analyst</b><br>"
            f"Version {__version__}<br><br>"
            "Inspect, visualize and safely manage Hugging Face Hub caches."
        )
        self.label_body.setTextFormat(Qt.TextFormat.RichText)
        self.label_body.setWordWrap(True)
        lay.addWidget(self.label_body)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok, parent=self)
        box.accepted.connect(self.accept)
        lay.addWidget(box)


class ProblemsDialog(QDialog):
    """Table of ``ModelEntry.problems`` for a pool of models (req. 14)."""

    def __init__(self, models: list[ModelEntry], *, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Problems")
        self.resize(680, 360)
        lay = QVBoxLayout(self)

        self.table: QTableWidget | None = None
        rows = [(m.repo_id, p) for m in models for p in (m.problems or ())]
        if not rows:
            info = QLabel("No problems recorded for the selected model(s).")
            info.setWordWrap(True)
            lay.addWidget(info)
        else:
            table = QTableWidget(len(rows), 2)
            table.setHorizontalHeaderLabels(["Model", "Problem"])
            table.verticalHeader().setVisible(False)
            table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            for r, (repo_id, problem) in enumerate(rows):
                table.setItem(r, 0, QTableWidgetItem(repo_id))
                table.setItem(r, 1, QTableWidgetItem(problem))
            table.horizontalHeader().setStretchLastSection(True)
            table.horizontalHeader().setSectionResizeMode(
                0, QHeaderView.ResizeMode.ResizeToContents
            )
            self.table = table
            lay.addWidget(table)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=self)
        box.rejected.connect(self.reject)
        box.accepted.connect(self.accept)
        box.button(QDialogButtonBox.StandardButton.Close).clicked.connect(self.accept)
        lay.addWidget(box)
