"""Tree model & filter proxy over a :class:`~hf_analyst.models.CacheScan` (SP-05).

The data side of the main view: a 3-level, read-only :class:`QAbstractItemModel`
(``OrgNode`` → ``ModelNode`` → detail rows) with tri-state checkboxes on models
and orgs, plus :class:`CacheFilterProxy` (recursive search + optional state
hiding + numeric/severity/string sorting).  Painting lives in
:mod:`hf_analyst.ui.delegates`; this module only supplies data.

Column contract (SP-05 req. 1)::

    0 Model / Node · 1 State · 2 Size · 3 Quantizations
    4 Storage & Symlinks · 5 Target Path / Mount

Check-state semantics (req. 3): only :class:`OrgNode` and :class:`ModelNode`
rows are checkable, on column 0 only.  The boolean is *stored* on model nodes;
an org's ``Qt.PartiallyChecked`` is computed from its children and never stored.
``setData(CheckStateRole)`` on an org propagates down to every child model;
on a model it checks just that model.  Every mutation emits ``dataChanged``
for the affected rows (and the affected org row when its aggregate flips).

The model is rebuilt from scratch on every :meth:`CacheTreeModel.set_scan`
(req.: never mutate nodes in place); previously checked repos are restored by
``repo_id`` across resets.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable, Iterable

from PySide6.QtCore import (
    QAbstractItemModel,
    QModelIndex,
    QSortFilterProxyModel,
    Qt,
)
from PySide6.QtGui import QColor, QIcon, QPixmap, QGuiApplication

from ..models import (
    BlobRef,
    CacheScan,
    CacheState,
    FileEntry,
    LinkStatus,
    ModelEntry,
    StorageTier,
)
from ..scanner import format_bytes

logger = logging.getLogger(__name__)

__all__ = [
    "COLUMNS",
    "COLUMN_COUNT",
    "SORT_ROLE",
    "state_label",
    "state_severity",
    "Node",
    "OrgNode",
    "ModelNode",
    "DetailNode",
    "FileNode",
    "CacheTreeModel",
    "CacheFilterProxy",
]

# --------------------------------------------------------------------------- #
# Column contract & shared helpers (SP-05 req. 1, 6)
# --------------------------------------------------------------------------- #
COLUMNS: tuple[str, ...] = (
    "Model / Node",
    "State",
    "Size",
    "Quantizations",
    "Storage & Symlinks",
    "Target Path / Mount",
)
COLUMN_COUNT: int = len(COLUMNS)

#: Custom role carrying the sort key (req. 6 pins ``Qt.UserRole + 1``): an
#: ``int`` where a number exists (state severity, byte count), else the display
#: string for locale-aware-ish text sorting.
SORT_ROLE: int = int(Qt.ItemDataRole.UserRole) + 1

#: Keyed by the enum's *value* so raw strings work too (str-Enum members hash
#: by name, not value — normalising avoids dict surprises).
STATE_LABELS: dict[str, str] = {
    "complete": "Complete",
    "partial": "Partial",
    "aborted": "Aborted",
    "unknown": "Unknown",
}
STATE_SEVERITY: dict[str, int] = {  # req. 6: ABORTED > PARTIAL > UNKNOWN > COMPLETE
    "complete": 0,
    "unknown": 1,
    "partial": 2,
    "aborted": 3,
}


def _enum_value(x):
    """``CacheState.COMPLETE`` / ``"complete"`` alike -> the plain value string."""
    if x is None:
        return None
    return getattr(x, "value", x)


def state_label(state) -> str:
    """Display name for a state (unknown inputs degrade to ``"Unknown"``)."""
    return STATE_LABELS.get(_enum_value(state), "Unknown")


def state_severity(state) -> int:
    """Sort severity: COMPLETE=0 < UNKNOWN=1 < PARTIAL=2 < ABORTED=3."""
    return STATE_SEVERITY.get(_enum_value(state), 0)


# --------------------------------------------------------------------------- #
# Node classes (req. 2) — plain objects; the model owns index creation
# --------------------------------------------------------------------------- #
class Node:
    """Base tree node.  ``parent``/``children`` wiring is done via :func:`_attach`."""

    kind = "node"
    checkable = False  # req. 3: only org & model rows carry checkboxes

    __slots__ = ("parent", "children", "checked")

    def __init__(self) -> None:
        self.parent: Node | None = None
        self.children: list[Node] = []
        self.checked: bool = False  # meaningful only when ``checkable``


class OrgNode(Node):
    """Level-0 organization / namespace (e.g. ``unsloth``).  Aggregates over child models."""

    kind = "org"
    checkable = True
    __slots__ = ("org",)

    def __init__(self, org: str) -> None:
        super().__init__()
        self.org = org


class ModelNode(Node):
    """Level-1 model repository — every column filled from one :class:`ModelEntry`."""

    kind = "model"
    checkable = True
    __slots__ = ("model",)

    def __init__(self, model: ModelEntry) -> None:
        super().__init__()
        self.model = model


class DetailNode(Node):
    """Level-2+ read-only row or group.

    ``group_kind`` selects the meaning of ``title``/``tooltip``::

    - ``"snapshot"``  — one per commit; children are :class:`FileNode` rows.
    - ``"problems"``  — container shown only when ``ModelEntry.problems`` is non-empty.
    - ``"shared"``    — container for the model's shared blobs (blob path + refcount).
    - ``"problem_row"`` / ``"shared_row"`` — leaf rows inside those containers.
    """

    kind = "detail"
    __slots__ = ("title", "group_kind", "tooltip_text")

    def __init__(self, title: str, group_kind: str = "", tooltip_text: str = "") -> None:
        super().__init__()
        self.title = title
        self.group_kind = group_kind
        self.tooltip_text = tooltip_text


class FileNode(Node):
    """Leaf row for one :class:`~hf_analyst.models.FileEntry` (rel_path, chain, size, quant)."""

    kind = "file"
    __slots__ = ("entry",)

    def __init__(self, entry: FileEntry) -> None:
        super().__init__()
        self.entry = entry


def _attach(parent: Node, child: Node) -> None:
    child.parent = parent
    parent.children.append(child)


def _chain_tooltip(entry: FileEntry) -> str:
    """Req. 2 — hop-listing tooltip ``snapshot -> blob -> master blob`` per hop."""
    chain = entry.chain
    if chain is None:
        return f"{entry.rel_path}: no traced chain"
    lines: list[str] = []
    start = str(chain.start) if chain.start is not None else entry.rel_path
    lines.append(f"{start}  [{chain.label}]")
    for i, hop in enumerate(chain.hops, 1):
        name = hop.path.name if hop.path is not None else "?"
        lines.append(f"hop {i}: {name} -> {hop.raw_target or '?'}")
    final = str(chain.final_target) if chain.final_target is not None else "(none)"
    lines.append(f"final: {final} ({'exists' if chain.final_exists else 'MISSING'})")
    if chain.cross_device:
        lines.append("cross-device link")
    if chain.error:
        lines.append(f"error: {chain.error}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# The model (reqs. 2–5, 7)
# --------------------------------------------------------------------------- #
class CacheTreeModel(QAbstractItemModel):
    """``QAbstractItemModel`` over a :class:`CacheScan`.

    Use :meth:`set_scan` to load/reset; check state survives resets by
    ``repo_id``.  All filesystem knowledge arrives via the scan — this module
    never touches disk or Qt widgets (req.: no IO here).
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._scan: CacheScan | None = None
        self._orgs: list[OrgNode] = []
        self._models: list[ModelNode] = []       # flat, in scan.models order (req. 4)
        self._by_repo: dict[str, ModelNode] = {}
        self._blob_by_name: dict[str, BlobRef] = {}
        self._deco_cache: dict[str, QIcon] = {}  # colour hex -> swatch icon

    # -- scan handling (req. 5) --------------------------------------------- #
    @property
    def scan(self) -> CacheScan | None:
        return self._scan

    def set_scan(self, scan: CacheScan | None) -> None:
        """Rebuild the whole tree from ``scan`` (nodes are never mutated in place).

        Wrapped in ``beginResetModel``/``endResetModel``; previously checked
        repos are restored by ``repo_id`` afterwards (unknown ids drop silently).
        """
        previous = {
            mn.model.repo_id for mn in self._models if mn.checked and mn.model.repo_id
        }
        self.beginResetModel()
        try:
            self._scan = scan
            self._orgs = []
            self._models = []
            self._by_repo = {}
            self._blob_by_name = {
                b.path.name: b for b in (scan.hub_blobs if scan is not None else ())
            }
            for m in list(scan.models) if scan is not None else []:
                key = m.org or "(no org)"
                org = self._orgs[-1] if self._orgs and self._orgs[-1].org == key else None
                if org is None:  # first-appearance order (scan.models is repo_id-sorted)
                    for candidate in self._orgs:
                        if candidate.org == key:
                            org = candidate
                            break
                if org is None:
                    org = OrgNode(key)
                    self._orgs.append(org)
                mn = ModelNode(m)
                _attach(org, mn)
                self._models.append(mn)
                if m.repo_id and m.repo_id not in self._by_repo:
                    self._by_repo[m.repo_id] = mn
                _build_model_children(mn, scan, self._blob_by_name)
        finally:
            self.endResetModel()
        if previous:  # silent restore — the reset already made views re-read everything
            for mn in self._models:
                if mn.model.repo_id in previous:
                    mn.checked = True
        logger.info(
            "tree model rebuilt: %d org(s), %d model(s)", len(self._orgs), len(self._models)
        )

    # -- check-state API (req. 4) -------------------------------------------- #
    def checked_models(self) -> list[ModelEntry]:
        """Checked models in scan order (``scan_cache`` sorts by ``repo_id``)."""
        return [mn.model for mn in self._models if mn.checked]

    def set_checked(self, repo_ids: Iterable[str]) -> None:
        """Make the checked set *exactly* ``repo_ids`` (replace semantics).

        Unknown repo ids are ignored.  Emits ``dataChanged`` (column 0,
        ``CheckStateRole``) for every model whose state flipped and for every
        org whose aggregate display flips.  This is the primitive behind
        :meth:`clear_checks`, :meth:`check_all` and :meth:`check_models`.
        """
        wanted = {str(r) for r in repo_ids}
        self._apply_checked(wanted)

    def check_models(self, predicate: Callable[[ModelEntry], bool]) -> None:
        """Check exactly the models matching ``predicate`` (e.g. state incomplete/aborted)."""
        if self._scan is None:
            return
        wanted = {
            m.repo_id for m in self._scan.models if m.repo_id and predicate(m)
        }
        self._apply_checked(wanted)

    def clear_checks(self) -> None:
        self._apply_checked(set())

    def check_all(self) -> None:
        self._apply_checked({mn.model.repo_id for mn in self._models if mn.model.repo_id})

    def stats(self) -> dict:
        """``checked_count`` / ``total_models`` / ``checked_bytes`` (logical)
        / ``checked_exclusive_bytes``.

        Computed from the stored nodes, so — per req. 7 — the result is
        *independent of any filter proxy* wired on top of this model.
        """
        checked = [mn for mn in self._models if mn.checked]
        return {
            "checked_count": len(checked),
            "total_models": len(self._models),
            "checked_bytes": sum(mn.model.size_logical for mn in checked),
            "checked_exclusive_bytes": sum(
                mn.model.size_exclusive for mn in checked
            ),
        }

    def node_for(self, index: QModelIndex) -> Node | None:
        """The :class:`Node` behind ``index`` (invalid indexes give ``None``)."""
        if not index.isValid():
            return None
        node = index.internalPointer()
        return node if isinstance(node, Node) else None

    def index_for_repo(self, repo_id: str) -> QModelIndex:
        """Column-0 index of the model row for ``repo_id`` (invalid when absent)."""
        mn = self._by_repo.get(repo_id)
        if mn is None:
            return QModelIndex()
        return self._index_of_node(mn)

    # -- internals: checking --------------------------------------------------- #
    @staticmethod
    def _org_check_state(org: OrgNode) -> Qt.CheckState:
        """Aggregate tri-state of ``org`` (req. 3 — computed, never stored)."""
        models = [c for c in org.children if isinstance(c, ModelNode)]
        if not models:
            return Qt.CheckState.Unchecked
        n = sum(1 for m in models if m.checked)
        if n == 0:
            return Qt.CheckState.Unchecked
        if n == len(models):
            return Qt.CheckState.Checked
        return Qt.CheckState.PartiallyChecked

    def _apply_checked(self, wanted: set[str]) -> None:
        orgs_seen: dict[OrgNode, Qt.CheckState] = {}
        for mn in self._models:
            p = mn.parent
            if isinstance(p, OrgNode):
                orgs_seen.setdefault(p, None)  # type: ignore[arg-type]
        before_org = {
            o: self._org_check_state(o) for o in orgs_seen
        }
        flipped: list[ModelNode] = []
        for mn in self._models:
            new = bool(mn.model.repo_id) and mn.model.repo_id in wanted
            if new != mn.checked:
                mn.checked = new
                flipped.append(mn)
        # emit per changed model row + every org whose aggregate display flipped
        for mn in flipped:
            idx = self._index_of_node(mn)
            if idx.isValid():
                self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.CheckStateRole])
        for org, old in before_org.items():
            new = self._org_check_state(org)
            if new is not old:
                idx = self._index_of_node(org)
                if idx.isValid():
                    self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.CheckStateRole])

    def _index_of_node(self, node: Node | None) -> QModelIndex:
        """Column-0 index representing ``node`` inside its siblings list."""
        if node is None:
            return QModelIndex()
        p = node.parent
        if p is None:
            try:
                row = self._orgs.index(node)
            except ValueError:
                return QModelIndex()
        else:
            try:
                row = p.children.index(node)
            except ValueError:
                return QModelIndex()
        return self.createIndex(row, 0, node)

    # -- QAbstractItemModel interface ------------------------------------------ #
    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        # Only column-0 cells own children (QAbstractItemModel contract; the
        # tester's "common error #3" fails otherwise: a column-1 index must not
        # see the same children as the column-0 index of the same row).
        if parent.isValid():
            if parent.column() != 0:
                return 0
            node = self.node_for(parent)
            return len(node.children) if isinstance(node, Node) else 0
        return len(self._orgs)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return COLUMN_COUNT

    def index(self, row: int, col: int, parent: QModelIndex = QModelIndex()) -> QModelIndex:
        if not (0 <= row < self.rowCount(parent)) or not (0 <= col < COLUMN_COUNT):
            return QModelIndex()
        node = self.node_for(parent)
        children = self._orgs if node is None else node.children
        return self.createIndex(row, col, children[row])

    def parent(self, index: QModelIndex) -> QModelIndex:
        if not index.isValid():
            return QModelIndex()
        node = self.node_for(index)
        if node is None:
            return QModelIndex()
        return self._index_of_node(node.parent)

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        """Req. 3 — org/model rows get ``ItemIsUserCheckable`` on column 0 only;
        detail/file rows are plain enabled+selectable; **nothing is ever editable**.
        """
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        node = self.node_for(index)
        f = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if node is not None and index.column() == 0 and node.checkable:
            f |= Qt.ItemFlag.ItemIsUserCheckable
        return f

    def headerData(
        self, section: int, orientation: Qt.Orientation,
        role: Qt.ItemDataRole = Qt.ItemDataRole.DisplayRole,
    ):
        if (
            orientation == Qt.Orientation.Horizontal
            and role == Qt.ItemDataRole.DisplayRole
            and 0 <= section < COLUMN_COUNT
        ):
            return COLUMNS[section]
        return None

    def data(self, index: QModelIndex, role: Qt.ItemDataRole = Qt.ItemDataRole.DisplayRole):
        """Display / ToolTip / Decoration (small swatch) / UserRole (node) /
        SORT_ROLE / CheckStateRole (column 0 only — req. 2)."""
        if not index.isValid():
            return None
        node = self.node_for(index)
        if node is None:
            return None
        col = index.column()

        if role == Qt.ItemDataRole.DisplayRole:
            return self._display(node, col)
        if role == Qt.ItemDataRole.ToolTipRole:
            tip = self._tooltip(node, col)
            return tip if tip else None
        if role == Qt.UserRole:  # the underlying node (req. 2)
            return node
        if role == SORT_ROLE:
            return self._sort_key(node, col)
        if role == Qt.ItemDataRole.CheckStateRole:
            if col != 0 or not node.checkable:
                return None
            if isinstance(node, OrgNode):
                return self._org_check_state(node)
            return (
                Qt.CheckState.Checked if node.checked else Qt.CheckState.Unchecked
            )
        if role == Qt.ItemDataRole.DecorationRole and col == 0:
            return self._swatch(node)
        return None

    def setData(
        self, index: QModelIndex, value,
        role: Qt.ItemDataRole = Qt.ItemDataRole.EditRole,
    ) -> bool:
        """Handle ``CheckStateRole`` only (req. 3).

        On an org → sets every child model; on a model → that model alone.
        ``Qt.PartiallyChecked`` is never *stored* — such writes are rejected
        (return ``False``, state untouched); orgs compute it for display only.
        """
        if role != Qt.ItemDataRole.CheckStateRole or not index.isValid():
            return False
        node = self.node_for(index)
        if not isinstance(node, (OrgNode, ModelNode)):
            return False
        try:
            state = value if isinstance(value, Qt.CheckState) else Qt.CheckState(int(value))
        except (TypeError, ValueError):
            return False
        if state is Qt.CheckState.PartiallyChecked:  # never stored (req. 3)
            return False
        checked = state is Qt.CheckState.Checked
        if isinstance(node, ModelNode):
            current = {mn.model.repo_id for mn in self._models if mn.checked}
            repo = node.model.repo_id
            self._apply_checked(current | {repo} if checked else current - {repo})
            return True
        # org → propagate to all child models (req. 3)
        repos = {c.model.repo_id for c in node.children if isinstance(c, ModelNode)}
        if checked:
            self._apply_checked(
                {mn.model.repo_id for mn in self._models if mn.checked} | repos
            )
        else:
            self._apply_checked(
                {mn.model.repo_id for mn in self._models if mn.checked} - repos
            )
        return True

    # -- per-node cell data ----------------------------------------------------- #
    def _display(self, node: Node, col: int) -> str:
        if isinstance(node, OrgNode):
            models = [c.model for c in node.children if isinstance(c, ModelNode)]
            if col == 0:
                return node.org
            if col == 1 and models:
                worst = max(models, key=lambda m: state_severity(m.state))
                return state_label(worst.state)
            if col == 2 and models:
                return format_bytes(sum(m.size_logical for m in models))
            return ""
        if isinstance(node, ModelNode):
            m = node.model
            if col == 0:
                return m.name or m.repo_id or "(unknown model)"
            if col == 1:
                return state_label(m.state)
            if col == 2:
                return format_bytes(m.size_logical)
            if col == 3:
                return ", ".join(m.quantizations)
            if col == 4:
                tier = _enum_value(m.storage_tier) or "unknown"
                txt = str(tier).upper()
                return f"{txt} · SYMLINKED" if m.external_symlink else txt
            if col == 5:
                return str(m.real_path or m.path or "")
            return ""
        if isinstance(node, FileNode):
            f = node.entry
            chain = f.chain
            if col == 0:
                return f.rel_path
            if col == 2:
                return format_bytes(f.size)
            if col == 3:
                return f.quant or ""
            if col == 4:
                return chain.label if chain is not None else ""
            if col == 5:
                return str(chain.final_target) if chain is not None and chain.final_target else ""
            return ""
        # DetailNode rows/groups
        if isinstance(node, DetailNode):
            return node.title if col == 0 else ""
        return ""

    def _tooltip(self, node: Node, col: int) -> str:
        if isinstance(node, OrgNode):
            if col != 0:
                return ""  # aggregates ride on the name cell's tooltip only
            models = [c.model for c in node.children if isinstance(c, ModelNode)]
            total = sum(m.size_logical for m in models)
            worst = max(models, key=lambda m: state_severity(m.state)) if models else None
            parts = [
                f"{len(models)} model(s)",
                f"{format_bytes(total)} logical",
            ]
            if worst is not None:
                parts.append(f"worst state: {state_label(worst.state).lower()}")
            return " · ".join(parts)
        if isinstance(node, ModelNode):
            m = node.model
            if col == 0:
                lines = [m.repo_id or "(unknown)"]
                if m.path is not None:
                    lines.append(f"path: {m.path}")
                if m.real_path is not None and m.real_path != m.path:
                    lines.append(f"resolved: {m.real_path}")
                if m.external_symlink and m.real_path is not None:
                    lines.append(
                        f"model dir is a symlink → {m.real_path}"
                    )  # req. 10 tooltip text lives on the model (no style-option toolTip)
                return "\n".join(lines)
            if col == 2:
                return (
                    f"logical {format_bytes(m.size_logical)} · "
                    f"shared {format_bytes(m.size_shared)} · "
                    f"exclusive {format_bytes(m.size_exclusive)}"
                )
            if col == 4:
                parts = [f"tier: {_enum_value(m.storage_tier) or 'unknown'}"]
                if m.mount is not None:
                    parts.append(f"mount: {m.mount.label}")
                if m.read_only:
                    parts.append("read-only")
                if m.external_symlink and m.real_path is not None:
                    # req. 10 — the delegate paints the chip; the tooltip text
                    # rides on ToolTipRole (QStyleOptionViewItem has no toolTip).
                    parts.append(f"model dir is a symlink → {m.real_path}")
                return "\n".join(parts)
            if col == 5 and m.real_path is not None:
                tail = []
                if m.mount is not None:
                    tail.append(m.mount.label)
                return f"{m.real_path}" + (f"\n({' · '.join(tail)})" if tail else "")
            return ""
        if isinstance(node, FileNode):
            if col in (0, 4):
                return _chain_tooltip(node.entry)  # req. 2 hop tooltip
            return ""
        if isinstance(node, DetailNode) and node.tooltip_text:
            return node.tooltip_text
        return ""

    def _sort_key(self, node: Node, col: int):
        if col == 1:  # state severity (org aggregates worst child)
            if isinstance(node, ModelNode):
                return state_severity(node.model.state)
            if isinstance(node, OrgNode):
                models = [c.model for c in node.children if isinstance(c, ModelNode)]
                return max((state_severity(m.state) for m in models), default=None)
            return None
        if col == 2:  # bytes — numeric everywhere a size exists
            if isinstance(node, OrgNode):
                models = [c.model for c in node.children if isinstance(c, ModelNode)]
                return sum(m.size_logical for m in models) if models else None
            if isinstance(node, ModelNode):
                return node.model.size_logical
            if isinstance(node, FileNode):
                return node.entry.size
            return None
        value = self._display(node, col)
        return str(value) if value != "" else ""

    def _swatch(self, node: Node):
        """DecorationRole: a small colour swatch (QIcon); delegates do the real painting."""
        from .delegates import state_color, status_color  # lazy: avoids an import cycle

        if isinstance(node, OrgNode):
            models = [c.model for c in node.children if isinstance(c, ModelNode)]
            if not models:
                return None
            worst = max(models, key=lambda m: state_severity(m.state))
            colour = state_color(worst.state)
        elif isinstance(node, ModelNode):
            colour = state_color(node.model.state)
        elif isinstance(node, FileNode) and node.entry.chain is not None:
            colour = status_color(node.entry.chain.status)
        else:
            return None
        cached = self._deco_cache.get(colour)
        if cached is not None:
            return cached
        if QGuiApplication.instance() is None:  # headless-logic guard (tests use qapp)
            return None
        pm = QPixmap(12, 12)
        pm.fill(QColor(colour))
        icon = QIcon(pm)
        self._deco_cache[colour] = icon
        return icon


# --------------------------------------------------------------------------- #
# Node-tree construction from a scan
# --------------------------------------------------------------------------- #
def _commit_for(entry: FileEntry) -> str:
    """The snapshot-commit segment of a file's path.

    That is the component right after ``snapshots`` in
    ``…/models--org--name/snapshots/<commit>/<rel_path>`` — **not** the direct
    parent, which is a subdirectory for files like ``Q8_0/shard.gguf`` or
    ``1_Pooling/config.json`` (live-cache fact, 2026-12-17).  Returns ``""``
    when no ``snapshots`` component exists.
    """
    candidates = []
    if entry.chain is not None and entry.chain.start is not None:
        candidates.append(entry.chain.start)
    if entry.snapshot_path is not None:
        candidates.append(entry.snapshot_path)
    for cand in candidates:
        try:
            parts = Path(cand).parts
        except TypeError:  # pragma: no cover - defensive
            continue
        for i in range(len(parts) - 2, -1, -1):  # last part is the file name
            if parts[i] == "snapshots" and i + 1 < len(parts):
                return str(parts[i + 1])
    return ""


def _build_model_children(
    mn: ModelNode, scan: CacheScan, blob_by_name: dict[str, BlobRef]
) -> None:
    """Attach req.-2 detail groups in order: Snapshot(s) → Problems → Shared blobs."""
    m = mn.model
    # -- snapshot groups (one per commit), children sorted FileNodes -----------
    groups: dict[str, list[FileEntry]] = {}
    for f in m.files:
        groups.setdefault(_commit_for(f), []).append(f)
    order = list(m.snapshots) + [c for c in groups if c not in m.snapshots]
    for commit in order:
        files = groups.get(commit)
        if not files:
            continue
        label = f"Snapshot {commit}" if commit else "Snapshot (unknown commit)"
        group = DetailNode(
            label,
            "snapshot",
            tooltip_text=f"{m.repo_id} @ {commit or '?'}\n{len(files)} file(s)",
        )
        _attach(mn, group)
        for f in sorted(files, key=lambda fe: fe.rel_path):
            _attach(group, FileNode(f))
    # -- problems group ---------------------------------------------------------
    if m.problems:
        pg = DetailNode(
            "Problems",
            "problems",
            tooltip_text=f"{len(m.problems)} problem(s) — see rows below",
        )
        _attach(mn, pg)
        for text in m.problems:
            _attach(pg, DetailNode(text, "problem_row", tooltip_text=text))
    # -- shared blobs group (blob path + refcount, req. 2) ----------------------
    if m.shared_blobs:
        sg = DetailNode(
            "Shared blobs",
            "shared",
            tooltip_text=(
                f"{len(m.shared_blobs)} blob(s) also referenced by other models — "
                "deleting one model keeps them"
            ),
        )
        _attach(mn, sg)
        for blob_id in m.shared_blobs:
            ref = blob_by_name.get(blob_id)
            if ref is not None:
                title = str(ref.path)
                tip = (
                    f"{ref.path}\nrefcount {ref.refcount}"
                    f"\nsize {format_bytes(ref.size)}"
                    + ("\nincomplete download" if ref.is_incomplete else "")
                )
            else:  # not in hub_blobs (e.g. model-local) — id only, no invented refcount
                title = f"(shared blob) {blob_id}"
                tip = f"blob id {blob_id}; refcount unknown in this scan"
            _attach(sg, DetailNode(title, "shared_row", tooltip_text=tip))


# --------------------------------------------------------------------------- #
# Filter / sort proxy (reqs. 6–7)
# --------------------------------------------------------------------------- #
class CacheFilterProxy(QSortFilterProxyModel):
    """Recursive search + optional state hiding + smart sorting over a :class:`CacheTreeModel`.

    - ``set_search_text``: case-insensitive substring against repo_id, org,
      quantizations and state names on model rows, detail titles and file names;
      an org/group row is accepted when **any descendant** matches (req. 6).
    - ``set_state_filter`` + ``set_hide_filtered(bool=False)``: the state set
      only *hides* rows in hide-mode; by default it highlights nothing visually
      here but :meth:`state_matches` lets SP-06 highlight instead (highlight-not-hide, req. 6).
    - Sorting uses the model's ``SORT_ROLE`` (req. 6): ints compare numerically
      (size, state severity); strings compare case-folded — a deterministic,
      dependency-free approximation of "locale-aware" ordering.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setRecursiveFilteringEnabled(True)  # req. 6
        self.setAutoAcceptChildRows(False)       # children filtered individually (req. 6)
        self.setSortRole(SORT_ROLE)              # pinned to Qt.UserRole + 1 (req. 6)
        self._search_text = ""
        self._states: set[str] = set()           # empty == all states (req. 6)
        self._hide_filtered = False

    # -- setters --------------------------------------------------------------- #
    @property
    def search_text(self) -> str:
        return self._search_text

    def _refresh_filter(self) -> None:
        """Re-run the filter.

        Qt 6.12 deprecated ``invalidateFilter()`` in favour of the
        ``beginFilterChange()/endFilterChange(Direction)`` pair; older Qt (the
        floor here is 6.8) only knows the old call, hence the branch.
        """
        if hasattr(QSortFilterProxyModel, "beginFilterChange"):
            self.beginFilterChange()
            self.endFilterChange(QSortFilterProxyModel.Direction.Both)
        else:  # pragma: no cover — Qt < 6.12
            self.invalidateFilter()

    def set_search_text(self, text: str | None) -> None:
        self._search_text = (text or "").strip().casefold()
        self._refresh_filter()

    @property
    def state_filter(self) -> set[str]:
        return set(self._states)

    def set_state_filter(self, states: Iterable[CacheState] | None) -> None:
        norm = {_enum_value(s) for s in (states or ()) if _enum_value(s)}
        self._states = norm  # empty set == all (req. 6)
        self._refresh_filter()

    @property
    def hide_filtered(self) -> bool:
        return self._hide_filtered

    def set_hide_filtered(self, flag: bool) -> None:
        """Hide-mode switch (default ``False`` → unchecked/unmatched items never vanish)."""
        self._hide_filtered = bool(flag)
        self._refresh_filter()

    # -- filtering --------------------------------------------------------------- #
    def _node_at(self, source_row: int, source_parent: QModelIndex) -> Node | None:
        src = self.sourceModel()
        if not isinstance(src, CacheTreeModel):
            return None
        idx = src.index(source_row, 0, source_parent)
        return src.node_for(idx)

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        node = self._node_at(source_row, source_parent)
        if node is None:
            return True  # unknown source → don't hide by accident
        return self._visible(node)

    def _visible(self, node: Node) -> bool:
        if not self._search_ok(node):
            return False
        if self._hide_filtered and not self._state_ok(node):
            return False
        return True

    def _search_ok(self, node: Node) -> bool:
        if not self._search_text:
            return True
        if self._direct_search_match(node):
            return True
        return any(self._search_ok(c) for c in node.children)

    def _direct_search_match(self, node: Node) -> bool:
        text = self._search_text
        if not text:
            return True
        needles: list[str] = []
        if isinstance(node, OrgNode):
            needles.append(node.org)
        elif isinstance(node, ModelNode):
            m = node.model
            needles += [
                m.repo_id, m.org, m.name,
                state_label(m.state), _enum_value(m.state) or "",
                ",".join(m.quantizations),
            ]
        elif isinstance(node, FileNode):
            needles.append(node.entry.rel_path)
        elif isinstance(node, DetailNode):
            # req. 6 limits the haystack to titles (group names, problem texts,
            # blob paths) + file names — NOT tooltips.
            needles.append(node.title)
        return any(text in n.casefold() for n in needles if n)

    def _enclosing_model(self, node: Node) -> ModelNode | None:
        cur = getattr(node, "parent", None)
        while cur is not None and not isinstance(cur, ModelNode):
            cur = cur.parent
        return cur if isinstance(cur, ModelNode) else None

    def _state_ok(self, node: Node) -> bool:
        """Hide-mode state gate for **every** row kind.

        - ``ModelNode`` → its own state must be in the filter set.
        - ``OrgNode``   → any descendant model matches (req. 6).
        - detail/file rows follow their *enclosing model* — they may not accept
          themselves independently, because Qt's recursive filtering re-accepts
          a rejected ancestor whenever a descendant accepts itself
          (``recursiveChildAcceptsRow``), which would resurrect models whose
          state was filtered out just because they have snapshot groups.
        """
        if not self._states:
            return True
        if isinstance(node, ModelNode):
            return (_enum_value(node.model.state) or "") in self._states
        if isinstance(node, OrgNode):
            return any(
                self._state_ok(c) for c in node.children if isinstance(c, ModelNode)
            )
        enclosing = self._enclosing_model(node)
        if enclosing is None:
            return True  # no model ancestor (defensive) → don't hide
        return (_enum_value(enclosing.model.state) or "") in self._states

    def state_matches(self, source_index: QModelIndex) -> bool:
        """Highlight helper (req. 6): ``True`` when the filter set is empty or the
        row's state — recursively for orgs — matches.  Expects an index of the
        wrapped :class:`CacheTreeModel` (SP-06 uses it to *highlight* rather than hide).
        """
        node = self._node_at(source_index.row(), source_index.parent())
        if node is None:
            src = self.sourceModel()
            node = src.node_for(source_index) if isinstance(src, CacheTreeModel) else None
        return True if node is None or not self._states else self._state_ok(node)

    # -- sorting (req. 6) ---------------------------------------------------------- #
    def lessThan(self, left: QModelIndex, right: QModelIndex) -> bool:
        """Compare two rows by the model's ``SORT_ROLE`` key.

        Qt passes **source-model** indices here (see the ``lessThan`` doc note),
        so read the role straight off the indexes instead of via ``self.data()``
        (which would try to map them as proxy indexes).  Ints compare numerically;
        everything else case-folded — a deterministic, dependency-free
        approximation of "locale-aware" string ordering (req. 6).
        """
        role = self.sortRole()
        lv = left.data(role) if left.isValid() else None
        rv = right.data(role) if right.isValid() else None
        if lv is None or rv is None:
            if (lv is None) != (rv is None):
                return rv is None  # missing keys sort last (ascending)
            return False
        if isinstance(lv, bool) or isinstance(rv, bool):  # never numeric-sort flags
            return str(lv).casefold() < str(rv).casefold()
        if isinstance(lv, (int, float)) and isinstance(rv, (int, float)):
            return lv < rv
        try:
            return str(lv).casefold() < str(rv).casefold()
        except Exception:  # pragma: no cover - defensive; QVariant never gets here
            return False