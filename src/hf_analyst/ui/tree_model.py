"""Tree model & filter proxy over a :class:`~hf_analyst.models.CacheScan` (SP-05, SP-13).

The data side of the main view: a 4-level, read-only :class:`QAbstractItemModel`
(``RootNode`` → ``OrgNode`` → ``ModelNode`` → detail rows) with tri-state
checkboxes on roots, orgs and models, plus :class:`CacheFilterProxy` (recursive
search + root filter + optional state hiding + numeric/severity/string
sorting).  Painting lives in :mod:`hf_analyst.ui.delegates`; this module only
supplies data.

SP-13 (multi-root): one ``RootNode`` per :class:`ModelRoot` in ``scan.roots``,
in scan order; a legacy scan with ``scan.roots == []`` synthesises exactly one
root (``id="hf-main"``, kind HF_CACHE) without touching disk.  Check state is
keyed by :func:`model_key` = ``(root_id, repo_id)`` so the same repo id in two
different roots is addressable independently.

Column contract (SP-05 req. 1)::

    0 Model / Node · 1 State · 2 Size · 3 Quantizations
    4 Storage & Symlinks · 5 Target Path / Mount

Check-state semantics (req. 3, SP-13 req. 5): :class:`RootNode`,
:class:`OrgNode` and :class:`ModelNode` rows are checkable, on column 0 only.
The boolean is *stored* on model nodes; a root's or org's
``Qt.PartiallyChecked`` is computed from its descendants and never stored.
``setData(CheckStateRole)`` on a root/org propagates down to every descendant
model; on a model it checks just that model.  Every mutation emits
``dataChanged`` for the affected rows (and the affected org/root rows when
their aggregate flips).

The model is rebuilt from scratch on every :meth:`CacheTreeModel.set_scan`
(req.: never mutate nodes in place); previously checked models are restored
by :func:`model_key` = ``(root_id, repo_id)`` across resets.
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
    LayoutKind,
    LinkStatus,
    ModelEntry,
    ModelRoot,
    RootKind,
    StorageTier,
)
from ..scanner import format_bytes

logger = logging.getLogger(__name__)

__all__ = [
    "COLUMNS",
    "COLUMN_COUNT",
    "SORT_ROLE",
    "ROOT_ID_ROLE",
    "LEGACY_ROOT_ID",
    "ROOT_KIND_ORDER",
    "state_label",
    "state_severity",
    "model_key",
    "chain_summary",
    "Node",
    "RootNode",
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

#: Custom role carrying the root id on ``RootNode`` rows (SP-13 req. 3).
ROOT_ID_ROLE: int = int(Qt.ItemDataRole.UserRole) + 2

#: Id of the synthetic root used for legacy scans (``scan.roots == []``).
LEGACY_ROOT_ID: str = "hf-main"

#: Sort order of root rows on string columns (SP-13 req. 8).
ROOT_KIND_ORDER: dict[str, int] = {
    "hf_cache": 0,
    "unsloth": 1,
    "lmstudio": 2,
    "hf_cache_external": 3,
    "models_folder": 4,
}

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


def model_key(model: ModelEntry) -> tuple[str, str]:
    """Stable identity of a model across roots (SP-13 req. 6).

    ``(root_id or "hf-main", repo_id or str(path))`` — never key checks by
    ``repo_id`` alone: two roots may hold the same repo id.
    """
    return (
        str(getattr(model, "root_id", "") or "") or LEGACY_ROOT_ID,
        str(getattr(model, "repo_id", "") or "") or str(getattr(model, "path", "") or ""),
    )


def _root_id(root: ModelRoot | None) -> str:
    return str(getattr(root, "id", "") or "") if root is not None else ""


def _root_kind_value(root: ModelRoot | None) -> str:
    return str(_enum_value(getattr(root, "kind", None)) or "")


def _is_hf_layout(model: ModelEntry) -> bool:
    return str(_enum_value(getattr(model, "layout", LayoutKind.HF_HUB)) or "") == LayoutKind.HF_HUB.value


def _org_key(model: ModelEntry) -> str:
    """Org row label: the org, ``(models)`` for flat folder models, ``(no org)`` for HF."""
    if getattr(model, "org", ""):
        return model.org
    return "(no org)" if _is_hf_layout(model) else "(models)"


def _legacy_root(scan: CacheScan) -> ModelRoot:
    """Synthesise the single root for a legacy scan (``scan.roots == []``).

    Pure value construction from scan fields — **no disk access**: ``exists``
    only reflects whether a cache root path was recorded (SP-13 req. 1).
    """
    root_path = scan.cache_root
    return ModelRoot(
        id=LEGACY_ROOT_ID,
        kind=RootKind.HF_CACHE,
        path=root_path,
        label="Hugging Face cache",
        source=str(scan.source or ""),
        exists=bool(root_path),
        layout=LayoutKind.HF_HUB,
        read_only=bool(scan.read_only),
        mount=scan.mount,
        model_count=len(scan.models),
        total_unique_bytes=int(scan.total_unique_bytes or 0),
        total_logical_bytes=int(scan.total_logical_bytes or 0),
    )


_CHAIN_PRIORITY = ("broken", "loop", "denied", "cascaded", "symlink", "real")


def chain_summary(models: Iterable[ModelEntry]) -> str | None:
    """Worst symlink-chain label across the file chains of ``models`` (SP-13 req. 13).

    Same vocabulary as :attr:`SymlinkChain.label` (``Real file``, ``1-hop``,
    ``Cascaded (N-hop)``, ``Broken``, ``Loop``, ``Denied``); ``None`` when no
    chain information exists at all.  Pure data helper (delegates paint it).
    """
    chains = []
    seen: set[int] = set()
    for m in models or ():
        candidates = []
        ch_map = getattr(m, "chains", None)
        if isinstance(ch_map, dict):
            candidates.extend(ch_map.values())
        for f in getattr(m, "files", ()) or ():
            ch = getattr(f, "chain", None)
            if ch is not None:
                candidates.append(ch)
        for ch in candidates:
            if ch is None or id(ch) in seen:
                continue
            seen.add(id(ch))
            chains.append(ch)
    if not chains:
        return None
    by_status: dict[str, list] = {}
    for ch in chains:
        status = str(_enum_value(getattr(ch, "status", None)) or "real")
        by_status.setdefault(status, []).append(ch)
    for status in _CHAIN_PRIORITY:
        if status not in by_status:
            continue
        if status == "broken":
            return "Broken"
        if status == "loop":
            return "Loop"
        if status == "denied":
            return "Denied"
        if status == "cascaded":
            n = max(int(getattr(ch, "hop_count", 0) or 0) for ch in by_status[status])
            return f"Cascaded ({n}-hop)"
        if status == "symlink":
            return "1-hop"
        return "Real file"
    return "Real file"


# --------------------------------------------------------------------------- #
# Node classes (req. 2) — plain objects; the model owns index creation
# --------------------------------------------------------------------------- #
class Node:
    """Base tree node.  ``parent``/``children`` wiring is done via :func:`_attach`."""

    kind = "node"
    checkable = False  # req. 3: only root, org & model rows carry checkboxes

    __slots__ = ("parent", "children", "checked")

    def __init__(self) -> None:
        self.parent: Node | None = None
        self.children: list[Node] = []
        self.checked: bool = False  # meaningful only when ``checkable``


class RootNode(Node):
    """Level-0 cache tree (SP-13) — one per :class:`ModelRoot` in ``scan.roots``.

    Values come from the :class:`ModelRoot` only (no IO); check state is
    computed from all descendant models and never stored.
    """

    kind = "root"
    checkable = True
    __slots__ = ("root",)

    def __init__(self, root: ModelRoot) -> None:
        super().__init__()
        self.root = root

    @property
    def root_id(self) -> str:
        return _root_id(self.root)


def _descendant_models(node: Node) -> list[ModelNode]:
    """Every :class:`ModelNode` beneath ``node`` (depth-first, tree order)."""
    out: list[ModelNode] = []
    for c in node.children:
        if isinstance(c, ModelNode):
            out.append(c)
        elif isinstance(c, (OrgNode, RootNode)):
            out.extend(_descendant_models(c))
    return out


class OrgNode(Node):
    """Level-1 organization / namespace (e.g. ``unsloth``).  Aggregates over child models."""

    kind = "org"
    checkable = True
    __slots__ = ("org",)

    def __init__(self, org: str) -> None:
        super().__init__()
        self.org = org


class ModelNode(Node):
    """Level-2 model repository — every column filled from one :class:`ModelEntry`."""

    kind = "model"
    checkable = True
    __slots__ = ("model",)

    def __init__(self, model: ModelEntry) -> None:
        super().__init__()
        self.model = model


class DetailNode(Node):
    """Level-3+ read-only row or group.

    ``group_kind`` selects the meaning of ``title``/``tooltip``::

    - ``"snapshot"``  — one per commit; children are :class:`FileNode` rows (HF layout).
    - ``"files"``     — single group of FileNodes for folder-layout models (SP-13).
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
    """``QAbstractItemModel`` over a :class:`CacheScan` (SP-05, SP-13).

    Use :meth:`set_scan` to load/reset; check state survives resets by
    :func:`model_key` = ``(root_id, repo_id)``.  All filesystem knowledge
    arrives via the scan — this module never touches disk or Qt widgets
    (req.: no IO here).
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._scan: CacheScan | None = None
        self._roots: list[RootNode] = []          # top level, in scan.roots order
        self._orgs: list[OrgNode] = []            # flat (all roots), first-appearance order
        self._models: list[ModelNode] = []        # flat, root order then model order
        self._by_repo: dict[str, ModelNode] = {}  # first match across roots (legacy)
        self._by_key: dict[tuple[str, str], ModelNode] = {}
        self._by_root: dict[str, RootNode] = {}
        self._blob_by_name: dict[str, BlobRef] = {}
        self._deco_cache: dict[str, QIcon] = {}   # colour hex -> swatch icon

    # -- scan handling (req. 5) --------------------------------------------- #
    @property
    def scan(self) -> CacheScan | None:
        return self._scan

    def set_scan(self, scan: CacheScan | None) -> None:
        """Rebuild the whole tree from ``scan`` (nodes are never mutated in place).

        Wrapped in ``beginResetModel``/``endResetModel``; previously checked
        models are restored by :func:`model_key` afterwards (unknown keys drop
        silently).  A scan with ``roots == []`` (legacy) synthesises one
        ``hf-main`` root; ``set_scan(None)`` builds an empty tree.
        """
        previous_keys = {model_key(mn.model) for mn in self._models if mn.checked}
        self.beginResetModel()
        try:
            self._scan = scan
            self._roots = []
            self._orgs = []
            self._models = []
            self._by_repo = {}
            self._by_key = {}
            self._by_root = {}
            self._blob_by_name = {
                b.path.name: b for b in (scan.hub_blobs if scan is not None else ())
            }
            if scan is not None:
                legacy = not scan.roots
                root_defs = [_legacy_root(scan)] if legacy else list(scan.roots)
                for r in root_defs:
                    rn = RootNode(r)
                    self._roots.append(rn)
                    self._by_root.setdefault(_root_id(r), rn)
                by_index: dict[int, list[ModelEntry]] = {i: [] for i in range(len(root_defs))}
                index_by_id: dict[str, int] = {}
                for i, r in enumerate(root_defs):
                    index_by_id.setdefault(_root_id(r), i)
                leftovers: list[ModelEntry] = []
                for m in list(scan.models):
                    if legacy:
                        by_index[0].append(m)
                        continue
                    rid = str(m.root_id or "")
                    i = index_by_id.get(rid)
                    if i is None and not rid:
                        i = 0  # untagged model → first root (defensive)
                    if i is None:
                        leftovers.append(m)
                    else:
                        by_index[i].append(m)
                if leftovers and self._roots:
                    # never drop a model: attach unknown-root models to root 0
                    by_index[0].extend(leftovers)
                    logger.warning(
                        "tree model: %d model(s) with unknown root_id attached to root %r",
                        len(leftovers), _root_id(self._roots[0].root),
                    )
                for i, rn in enumerate(self._roots):
                    orgs_by_key: dict[str, OrgNode] = {}
                    for m in by_index[i]:
                        okey = _org_key(m)
                        org = orgs_by_key.get(okey)
                        if org is None:
                            org = OrgNode(okey)
                            orgs_by_key[okey] = org
                            self._orgs.append(org)
                            _attach(rn, org)
                        mn = ModelNode(m)
                        _attach(org, mn)
                        self._models.append(mn)
                        self._by_key.setdefault(model_key(m), mn)
                        if m.repo_id and m.repo_id not in self._by_repo:
                            self._by_repo[m.repo_id] = mn
                        _build_model_children(mn, scan, self._blob_by_name)
        finally:
            self.endResetModel()
        if previous_keys:  # silent restore — the reset already made views re-read everything
            for mn in self._models:
                if model_key(mn.model) in previous_keys:
                    mn.checked = True
        logger.info(
            "tree model rebuilt: %d root(s), %d org(s), %d model(s)",
            len(self._roots), len(self._orgs), len(self._models),
        )

    # -- check-state API (req. 4, 6) ----------------------------------------- #
    def checked_models(self) -> list[ModelEntry]:
        """Checked models in scan order (root order, then model order)."""
        return [mn.model for mn in self._models if mn.checked]

    def checked_keys(self) -> list[tuple[str, str]]:
        """``model_key`` of every checked model, in tree order (SP-13 req. 6)."""
        return [model_key(mn.model) for mn in self._models if mn.checked]

    def checked_models_by_root(self) -> dict[str, list[ModelEntry]]:
        """``{root_id: [checked models]}`` in root order, non-empty roots only."""
        out: dict[str, list[ModelEntry]] = {}
        for rn in self._roots:
            ms = [mn.model for mn in _descendant_models(rn) if mn.checked]
            if ms:
                out[_root_id(rn.root)] = ms
        return out

    def set_checked(self, repo_ids: Iterable[str]) -> None:
        """Make the checked set *exactly* ``repo_ids`` (replace semantics, legacy).

        Matches by ``repo_id`` across **all** roots (a repo present in two
        roots checks both — use :meth:`set_checked_keys` for exact control).
        Unknown repo ids are ignored.  Emits ``dataChanged`` (column 0,
        ``CheckStateRole``) for every model whose state flipped and for every
        org/root whose aggregate display flips.
        """
        wanted = {str(r) for r in repo_ids}
        keys = {
            model_key(mn.model) for mn in self._models
            if mn.model.repo_id and mn.model.repo_id in wanted
        }
        self._apply_checked_keys(keys)

    def set_checked_keys(self, keys: Iterable[tuple[str, str]]) -> None:
        """Make the checked set *exactly* ``keys`` (``(root_id, repo_id)`` pairs)."""
        wanted: set[tuple[str, str]] = set()
        for k in keys:
            try:
                wanted.add((str(k[0]), str(k[1])))
            except (TypeError, IndexError, KeyError):
                continue
        self._apply_checked_keys(wanted)

    def check_models(self, predicate: Callable[[ModelEntry], bool]) -> None:
        """Check exactly the models matching ``predicate`` (across all roots)."""
        if self._scan is None:
            return
        keys = {model_key(mn.model) for mn in self._models if predicate(mn.model)}
        self._apply_checked_keys(keys)

    def clear_checks(self) -> None:
        self._apply_checked_keys(set())

    def check_all(self) -> None:
        self._apply_checked_keys({model_key(mn.model) for mn in self._models})

    def stats(self) -> dict:
        """``checked_count`` / ``total_models`` / ``checked_bytes`` (logical)
        / ``checked_exclusive_bytes`` plus ``by_root`` (SP-13 req. 6).

        Computed from the stored nodes, so — per req. 7 — the result is
        *independent of any filter proxy* wired on top of this model.
        """
        checked = [mn for mn in self._models if mn.checked]
        by_root: dict[str, dict] = {}
        for rn in self._roots:
            ms = _descendant_models(rn)
            ch = [mn for mn in ms if mn.checked]
            by_root[_root_id(rn.root)] = {
                "checked_count": len(ch),
                "total_models": len(ms),
                "checked_bytes": sum(mn.model.size_logical for mn in ch),
                "checked_exclusive_bytes": sum(mn.model.size_exclusive for mn in ch),
            }
        return {
            "checked_count": len(checked),
            "total_models": len(self._models),
            "checked_bytes": sum(mn.model.size_logical for mn in checked),
            "checked_exclusive_bytes": sum(
                mn.model.size_exclusive for mn in checked
            ),
            "by_root": by_root,
        }

    def node_for(self, index: QModelIndex) -> Node | None:
        """The :class:`Node` behind ``index`` (invalid indexes give ``None``)."""
        if not index.isValid():
            return None
        node = index.internalPointer()
        return node if isinstance(node, Node) else None

    def index_for_repo(self, repo_id: str) -> QModelIndex:
        """Column-0 index of the first model row for ``repo_id`` (invalid when absent)."""
        mn = self._by_repo.get(repo_id)
        if mn is None:
            return QModelIndex()
        return self._index_of_node(mn)

    def index_for_key(self, key: tuple[str, str]) -> QModelIndex:
        """Column-0 index of the model with exact ``(root_id, repo_id)`` key."""
        try:
            k = (str(key[0]), str(key[1]))
        except (TypeError, IndexError, KeyError):
            return QModelIndex()
        mn = self._by_key.get(k)
        if mn is None:
            return QModelIndex()
        return self._index_of_node(mn)

    def index_for_root(self, root_id: str) -> QModelIndex:
        """Column-0 index of the ``RootNode`` row for ``root_id``."""
        rn = self._by_root.get(str(root_id or ""))
        if rn is None:
            return QModelIndex()
        return self._index_of_node(rn)

    @property
    def root_nodes(self) -> list[RootNode]:
        """The top-level ``RootNode`` list in scan order (copy)."""
        return list(self._roots)

    def root_ids(self) -> list[str]:
        return [_root_id(rn.root) for rn in self._roots]

    def models_in_root(self, root_id: str) -> list[ModelEntry]:
        """Models under ``root_id`` in tree order (``[]`` when unknown)."""
        rn = self._by_root.get(str(root_id or ""))
        if rn is None:
            return []
        return [mn.model for mn in _descendant_models(rn)]

    # -- internals: checking --------------------------------------------------- #
    @staticmethod
    def _check_state_of(models: list[ModelNode]) -> Qt.CheckState:
        """Tri-state aggregate over ``models`` (computed, never stored)."""
        if not models:
            return Qt.CheckState.Unchecked
        n = sum(1 for m in models if m.checked)
        if n == 0:
            return Qt.CheckState.Unchecked
        if n == len(models):
            return Qt.CheckState.Checked
        return Qt.CheckState.PartiallyChecked

    @classmethod
    def _org_check_state(cls, org: OrgNode) -> Qt.CheckState:
        """Aggregate tri-state of ``org`` (req. 3 — computed, never stored)."""
        return cls._check_state_of(
            [c for c in org.children if isinstance(c, ModelNode)]
        )

    @classmethod
    def _root_check_state(cls, rn: RootNode) -> Qt.CheckState:
        """Aggregate tri-state of ``rn`` over all descendant models (SP-13 req. 5)."""
        return cls._check_state_of(_descendant_models(rn))

    def _apply_checked_keys(self, wanted: set[tuple[str, str]]) -> None:
        """Set checked state from exact model keys; emit dataChanged for flips."""
        before_org = {o: self._org_check_state(o) for o in self._orgs}
        before_root = {r: self._root_check_state(r) for r in self._roots}
        flipped: list[ModelNode] = []
        for mn in self._models:
            new = model_key(mn.model) in wanted
            if new != mn.checked:
                mn.checked = new
                flipped.append(mn)
        # emit per changed model row + every org/root whose aggregate display flipped
        for mn in flipped:
            idx = self._index_of_node(mn)
            if idx.isValid():
                self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.CheckStateRole])
        for org, old in before_org.items():
            if self._org_check_state(org) is not old:
                idx = self._index_of_node(org)
                if idx.isValid():
                    self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.CheckStateRole])
        for rn, old in before_root.items():
            if self._root_check_state(rn) is not old:
                idx = self._index_of_node(rn)
                if idx.isValid():
                    self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.CheckStateRole])

    def _apply_checked(self, wanted: set[str]) -> None:
        """Legacy repo-id check setter (matches ``repo_id`` across all roots)."""
        keys = {
            model_key(mn.model) for mn in self._models
            if mn.model.repo_id and mn.model.repo_id in wanted
        }
        self._apply_checked_keys(keys)

    def _index_of_node(self, node: Node | None) -> QModelIndex:
        """Column-0 index representing ``node`` inside its siblings list."""
        if node is None:
            return QModelIndex()
        p = node.parent
        if p is None:
            try:
                row = self._roots.index(node)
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
        return len(self._roots)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return COLUMN_COUNT

    def index(self, row: int, col: int, parent: QModelIndex = QModelIndex()) -> QModelIndex:
        if not (0 <= row < self.rowCount(parent)) or not (0 <= col < COLUMN_COUNT):
            return QModelIndex()
        node = self.node_for(parent)
        children = self._roots if node is None else node.children
        return self.createIndex(row, col, children[row])

    def parent(self, index: QModelIndex) -> QModelIndex:
        if not index.isValid():
            return QModelIndex()
        node = self.node_for(index)
        if node is None:
            return QModelIndex()
        return self._index_of_node(node.parent)

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        """Req. 3 — root/org/model rows get ``ItemIsUserCheckable`` on column 0 only;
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
        if role == ROOT_ID_ROLE:
            return _root_id(node.root) if isinstance(node, RootNode) and col == 0 else None
        if role == SORT_ROLE:
            return self._sort_key(node, col)
        if role == Qt.ItemDataRole.CheckStateRole:
            if col != 0 or not node.checkable:
                return None
            if isinstance(node, RootNode):
                return self._root_check_state(node)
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
        """Handle ``CheckStateRole`` only (req. 3, SP-13 req. 5).

        On a root → sets every descendant model; on an org → every child model;
        on a model → that model alone.  ``Qt.PartiallyChecked`` is never
        *stored* — such writes are rejected (return ``False``, state untouched);
        roots and orgs compute it for display only.
        """
        if role != Qt.ItemDataRole.CheckStateRole or not index.isValid():
            return False
        node = self.node_for(index)
        if not isinstance(node, (RootNode, OrgNode, ModelNode)):
            return False
        try:
            state = value if isinstance(value, Qt.CheckState) else Qt.CheckState(int(value))
        except (TypeError, ValueError):
            return False
        if state is Qt.CheckState.PartiallyChecked:  # never stored (req. 3)
            return False
        checked = state is Qt.CheckState.Checked
        current = {model_key(mn.model) for mn in self._models if mn.checked}
        if isinstance(node, ModelNode):
            key = model_key(node.model)
            self._apply_checked_keys(current | {key} if checked else current - {key})
            return True
        if isinstance(node, RootNode):
            targets = {model_key(mn.model) for mn in _descendant_models(node)}
        else:  # org → propagate to all child models (req. 3)
            targets = {
                model_key(c.model) for c in node.children if isinstance(c, ModelNode)
            }
        if checked:
            self._apply_checked_keys(current | targets)
        else:
            self._apply_checked_keys(current - targets)
        return True

    # -- per-node cell data ----------------------------------------------------- #
    def _display(self, node: Node, col: int) -> str:
        if isinstance(node, RootNode):
            return _root_display(node, col)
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
                parts = [str(tier).upper()]
                if not _is_hf_layout(m):  # folder models: tier + chain summary
                    summary = chain_summary([m])
                    if summary:
                        parts.append(summary)
                if m.external_symlink:
                    parts.append("SYMLINKED")
                return " · ".join(parts)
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
        if isinstance(node, RootNode):
            return _root_tooltip(node, col)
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
                if not _is_hf_layout(m):
                    summary = chain_summary([m])
                    if summary:
                        parts.append(f"chains: {summary}")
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
        if col == 1:  # state severity (org/root aggregate worst child)
            if isinstance(node, ModelNode):
                return state_severity(node.model.state)
            if isinstance(node, (OrgNode, RootNode)):
                models = [mn.model for mn in _descendant_models(node)]
                return max((state_severity(m.state) for m in models), default=None)
            return None
        if col == 2:  # bytes — numeric everywhere a size exists
            if isinstance(node, RootNode):
                return int(getattr(node.root, "total_unique_bytes", 0) or 0)
            if isinstance(node, OrgNode):
                models = [c.model for c in node.children if isinstance(c, ModelNode)]
                return sum(m.size_logical for m in models) if models else None
            if isinstance(node, ModelNode):
                return node.model.size_logical
            if isinstance(node, FileNode):
                return node.entry.size
            return None
        if isinstance(node, RootNode) and col == 3:
            return len(_descendant_models(node))
        value = self._display(node, col)
        return str(value) if value != "" else ""

    def _swatch(self, node: Node):
        """DecorationRole: a small colour swatch (QIcon); delegates do the real painting."""
        from .delegates import kind_color, state_color, status_color  # lazy: avoids an import cycle

        if isinstance(node, RootNode):
            colour = kind_color(node.root.kind)
        elif isinstance(node, OrgNode):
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
# Root-row data helpers (SP-13 reqs. 3, 5)
# --------------------------------------------------------------------------- #
def _root_model_entries(rn: RootNode) -> list[ModelEntry]:
    return [mn.model for mn in _descendant_models(rn)]


def _root_quants(rn: RootNode) -> list[str]:
    """Distinct quant labels across the root's models, first-seen order."""
    labels: list[str] = []
    for m in _root_model_entries(rn):
        for q in getattr(m, "quantizations", ()) or ():
            s = str(q).strip()
            if s and s not in labels:
                labels.append(s)
    return labels


def _layout_label(layout) -> str:
    return "HF hub" if str(_enum_value(layout) or "") == LayoutKind.HF_HUB.value else "models"


def _root_display(rn: RootNode, col: int) -> str:
    r = rn.root
    models = _root_model_entries(rn)
    if col == 0:
        return str(getattr(r, "display_name", "") or _root_kind_value(r) or "root")
    if col == 1:
        if not models:
            return ""
        worst = max(models, key=lambda m: state_severity(m.state))
        return state_label(worst.state)
    if col == 2:
        if not models:
            return ""
        return format_bytes(int(getattr(r, "total_unique_bytes", 0) or 0))
    if col == 3:
        labels = _root_quants(rn)
        if not labels:
            return ""
        text = ", ".join(labels[:3])
        if len(labels) > 3:
            text += f", +{len(labels) - 3}"
        return text
    if col == 4:
        from .delegates import kind_label  # lazy: avoids an import cycle

        text = kind_label(r.kind)
        return f"{text} · RO" if getattr(r, "read_only", False) else text
    if col == 5:
        path = getattr(r, "path", None)
        return str(path) if path is not None else ""
    return ""


def _root_tooltip(rn: RootNode, col: int) -> str:
    r = rn.root
    models = _root_model_entries(rn)
    if col == 0:
        lines = [str(getattr(r, "display_name", "") or "root")]
        path = getattr(r, "path", None)
        real_path = getattr(r, "real_path", None)
        lines.append(f"path: {path if path is not None else '(none)'}")
        if real_path is not None and str(real_path) != str(path):
            lines.append(f"resolved: {real_path}")
        lines.append(f"kind: {_root_kind_value(r) or 'unknown'}")
        source = str(getattr(r, "source", "") or "")
        lines.append(f"source: {source or '(unknown)'}")
        lines.append(f"models: {len(models)}")
        lines.append(f"layout: {str(_enum_value(getattr(r, 'layout', None)) or 'unknown')}")
        if getattr(r, "read_only", False):
            lines.append("read-only mount — move, delete and redownload disabled")
        for w in getattr(r, "warnings", ()) or ():
            lines.append(f"warning: {w}")
        for p in getattr(r, "problems", ()) or ():
            lines.append(f"problem: {p}")
        return "\n".join(lines)
    if col == 1:
        if not models:
            return ""
        counts = {v: 0 for v in ("complete", "partial", "aborted", "unknown")}
        for m in models:
            key = str(_enum_value(m.state) or "unknown")
            counts[key] = counts.get(key, 0) + 1
        parts = [f"{len(models)} model(s)"]
        for key in ("complete", "partial", "aborted", "unknown"):
            if counts.get(key):
                parts.append(f"{key} {counts[key]}")
        return " · ".join(parts)
    if col == 2:
        if not models:
            return ""
        return (
            f"{len(models)} models · unique "
            f"{format_bytes(int(getattr(r, 'total_unique_bytes', 0) or 0))} · "
            f"logical {format_bytes(int(getattr(r, 'total_logical_bytes', 0) or 0))}"
        )
    if col == 3:
        labels = _root_quants(rn)
        return ", ".join(labels) if labels else ""
    if col == 4:
        lines = [f"layout: {_layout_label(getattr(r, 'layout', None))}"]
        mount = getattr(r, "mount", None)
        if mount is not None:
            lines.append(f"mount: {mount.label}")
        if getattr(r, "read_only", False):
            lines.append("read-only mount — destructive actions disabled")
        return "\n".join(lines)
    if col == 5:
        path = getattr(r, "path", None)
        lines = [str(path) if path is not None else "(none)"]
        mount = getattr(r, "mount", None)
        if mount is not None:
            lines.append(f"mount: {mount.label}")
        source = str(getattr(r, "source", "") or "")
        if source:
            lines.append(f"source: {source}")
        for w in getattr(r, "warnings", ()) or ():
            lines.append(f"warning: {w}")
        for p in getattr(r, "problems", ()) or ():
            lines.append(f"problem: {p}")
        return "\n".join(lines)
    return ""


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
    """Attach detail groups in order.

    HF-hub layout: Snapshot(s) → Problems → Shared blobs (SP-05 req. 2).
    Folder layouts (SP-13 req. 4): a single ``Files`` group (sorted FileNodes)
    → Problems → Shared blobs.
    """
    m = mn.model
    if not _is_hf_layout(m):
        # -- folder model: one Files group -------------------------------------
        if m.files:
            target = m.path or m.real_path or "(unknown)"
            group = DetailNode(
                "Files",
                "files",
                tooltip_text=f"{len(m.files)} file(s) in {target}",
            )
            _attach(mn, group)
            for f in sorted(m.files, key=lambda fe: fe.rel_path):
                _attach(group, FileNode(f))
    else:
        # -- snapshot groups (one per commit), children sorted FileNodes -------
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
    """Recursive search + root filter + optional state hiding + smart sorting.

    - ``set_root_filter(root_id)`` (SP-13 req. 8): ``None`` shows every tree;
      a root id accepts only that root's subtree (empty roots are hidden).
    - ``set_search_text``: case-insensitive substring against repo_id, org,
      quantizations and state names on model rows, detail titles, file names
      and root rows (display name, kind value, label, path, source — a
      matching root pulls in its whole subtree); an org/group row is accepted
      when **any descendant** matches (req. 6).
    - ``set_state_filter`` + ``set_hide_filtered(bool=False)``: the state set
      only *hides* rows in hide-mode; by default it highlights nothing visually
      here but :meth:`state_matches` lets SP-06 highlight instead (highlight-not-hide, req. 6).
    - Sorting uses the model's ``SORT_ROLE`` (req. 6): ints compare numerically
      (size, state severity); strings compare case-folded — a deterministic,
      dependency-free approximation of "locale-aware" ordering.  Root rows
      sort by kind order + label on string columns (SP-13 req. 8).
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setRecursiveFilteringEnabled(True)  # req. 6
        self.setAutoAcceptChildRows(False)       # children filtered individually (req. 6)
        self.setSortRole(SORT_ROLE)              # pinned to Qt.UserRole + 1 (req. 6)
        self._search_text = ""
        self._states: set[str] = set()           # empty == all states (req. 6)
        self._hide_filtered = False
        self._root_filter: str | None = None     # None == all trees (SP-13)

    # -- setters --------------------------------------------------------------- #
    @property
    def search_text(self) -> str:
        return self._search_text

    @property
    def root_filter(self) -> str | None:
        return self._root_filter

    def set_root_filter(self, root_id: str | None) -> None:
        """Restrict the view to one cache tree (``None`` clears the filter)."""
        self._root_filter = str(root_id) if root_id else None
        self._refresh_filter()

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

    def _root_of(self, node: Node) -> RootNode | None:
        cur: Node | None = node
        while cur is not None:
            if isinstance(cur, RootNode):
                return cur
            cur = cur.parent
        return None

    def _visible(self, node: Node) -> bool:
        if isinstance(node, RootNode):
            if self._root_filter is not None:
                if _root_id(node.root) != self._root_filter:
                    return False
                if not node.children:
                    return False  # empty roots are hidden in filter mode
                if not any(self._visible(c) for c in node.children):
                    return False
            if not self._search_ok(node):
                return False
            if self._hide_filtered and not self._state_ok(node):
                return False
            return True
        if self._root_filter is not None:
            rn = self._root_of(node)
            if rn is not None and _root_id(rn.root) != self._root_filter:
                return False
        if not self._search_ok(node):
            return False
        if self._hide_filtered and not self._state_ok(node):
            return False
        return True

    def _search_ok(self, node: Node) -> bool:
        if not self._search_text:
            return True
        if not isinstance(node, RootNode):
            # a root whose own text matches pulls in its whole subtree
            rn = self._root_of(node)
            if rn is not None and self._direct_search_match(rn):
                return True
        if self._direct_search_match(node):
            return True
        return any(self._search_ok(c) for c in node.children)

    def _direct_search_match(self, node: Node) -> bool:
        text = self._search_text
        if not text:
            return True
        needles: list[str] = []
        if isinstance(node, RootNode):
            r = node.root
            path = getattr(r, "path", None)
            real_path = getattr(r, "real_path", None)
            needles += [
                str(getattr(r, "display_name", "") or ""),
                _root_kind_value(r),
                str(getattr(r, "label", "") or ""),
                str(path) if path is not None else "",
                str(real_path) if real_path is not None else "",
                str(getattr(r, "source", "") or ""),
            ]
        elif isinstance(node, OrgNode):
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
        if isinstance(node, (OrgNode, RootNode)):
            return any(
                self._state_ok(c) for c in node.children if isinstance(c, (ModelNode, OrgNode))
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
        lnode = left.data(Qt.UserRole) if left.isValid() else None
        rnode = right.data(Qt.UserRole) if right.isValid() else None
        if isinstance(lnode, RootNode) and isinstance(rnode, RootNode):
            lk = _root_sort_key(lnode, left.column(), left.data(Qt.ItemDataRole.DisplayRole))
            rk = _root_sort_key(rnode, right.column(), right.data(Qt.ItemDataRole.DisplayRole))
            return lk < rk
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


def _root_sort_key(rn: RootNode, col: int, display_text=None):
    """Sort key for root rows (SP-13 req. 8).

    State → worst descendant severity; Size → ``total_unique_bytes``; Quant →
    model count; string columns → ``(kind order, label)``.
    """
    r = rn.root
    if col == 1:
        models = _root_model_entries(rn)
        return max((state_severity(m.state) for m in models), default=-1)
    if col == 2:
        return int(getattr(r, "total_unique_bytes", 0) or 0)
    if col == 3:
        return len(_root_model_entries(rn))
    order = ROOT_KIND_ORDER.get(_root_kind_value(r), len(ROOT_KIND_ORDER))
    label = display_text if display_text is not None else _root_display(rn, col)
    return (order, str(label or "").casefold())