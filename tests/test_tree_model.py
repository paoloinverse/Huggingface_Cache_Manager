"""SP-05 acceptance tests — :mod:`hf_analyst.ui.tree_model` (run offscreen).

Covers the subplan test plan: hierarchy & columns on a 2-org fixture, ``data()``
for every role, tri-state propagation up *and* down, ``checked_models`` ordering,
check preservation across ``set_scan``, predicate checking, numeric/severity/
string sorting through :class:`CacheFilterProxy`, recursive filter acceptance and
state hide-mode — plus :class:`QAbstractItemModelTester` (Warning mode, message
captured via ``qInstallMessageHandler``) on the shared-blob fixture **and** on a
live-cache scan (``realcache`` marker).
"""
from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QModelIndex, Qt, qInstallMessageHandler
from PySide6.QtTest import QAbstractItemModelTester

from hf_analyst.models import (
    BlobRef,
    CacheScan,
    CacheState,
    FileEntry,
    LayoutKind,
    LinkStatus,
    ModelEntry,
    ModelRoot,
    MountInfo,
    RootKind,
    StorageTier,
    SymlinkChain,
    SymlinkHop,
)
from hf_analyst.multiscan import scan_roots
from hf_analyst.roots import make_root
from hf_analyst.scanner import scan_cache
from hf_analyst.ui.tree_model import (
    COLUMNS,
    COLUMN_COUNT,
    LEGACY_ROOT_ID,
    ROOT_ID_ROLE,
    SORT_ROLE,
    CacheFilterProxy,
    CacheTreeModel,
    DetailNode,
    FileNode,
    ModelNode,
    OrgNode,
    RootNode,
    chain_summary,
    model_key,
)

DISPLAY = Qt.ItemDataRole.DisplayRole
TOOLTIP = Qt.ItemDataRole.ToolTipRole
DECORATION = Qt.ItemDataRole.DecorationRole
USERROLE = Qt.UserRole
CHECKSTATE = Qt.ItemDataRole.CheckStateRole
FLAG_CHECKABLE = Qt.ItemFlag.ItemIsUserCheckable
FLAG_EDITABLE = Qt.ItemFlag.ItemIsEditable
FLAG_ENABLED = Qt.ItemFlag.ItemIsEnabled
FLAG_SELECTABLE = Qt.ItemFlag.ItemIsSelectable


# --------------------------------------------------------------------------- #
# builders & walkers
# --------------------------------------------------------------------------- #
def chain(start: str, *, status: LinkStatus, hops=None, final=None,
           exists=True, cross=False) -> SymlinkChain:
    return SymlinkChain(
        start=Path(start),
        hops=[SymlinkHop(path=Path(h[0]), raw_target=h[1]) for h in (hops or ())],
        final_target=Path(final) if final else None,
        final_exists=exists,
        status=status,
        cross_device=cross,
    )


def file_entry(rel: str, commit: str = "deadbeef", *, size: int = 1024,
               quant=None, status: LinkStatus = LinkStatus.REAL, hops=(),
               final="/hub/blobs/aa/aabbcc") -> FileEntry:
    return FileEntry(
        rel_path=rel,
        snapshot_path=Path(f"/hub/models--acme--x/snapshots/{commit}/{rel}"),
        chain=chain(
            f"/hub/models--acme--x/snapshots/{commit}/{rel}",
            status=status, hops=hops, final=final,
            exists=status not in (LinkStatus.BROKEN,),
        ),
        size=size, quant=quant, is_weight=bool(quant),
    )


def model(repo: str, **kw) -> ModelEntry:
    org, _, name = repo.partition("/")
    return ModelEntry(org=org, name=name, **kw)


@pytest.fixture
def two_org_scan() -> CacheScan:
    """Hand-built 2-org scan (no filesystem): deterministic sizes/states."""
    a1 = model("acme/alpha", state=CacheState.COMPLETE, size_logical=50_000,
               quantizations=["Q8_0"], primary_quant="Q8_0",
               snapshots=["deadbeef"], storage_tier=StorageTier.HOT)
    a1.files = [file_entry("w.gguf", size=50_000, quant="Q8_0",
                           status=LinkStatus.SYMLINK,
                           hops=[("/s/w.gguf", "../../blobs/aabb")],
                           final="/hub/blobs/aa/aabb")]
    a2 = model("acme/beta-x", state=CacheState.ABORTED, size_logical=2_000_000,
               problems=["broken symlink: missing.safetensors"], shared_blobs=["aabb"])
    b1 = model("badco/gamma", state=CacheState.PARTIAL, size_logical=300_000,
               quantizations=["BF16", "Q4_K_M", "FP16", "F32"], primary_quant="BF16")
    scan = CacheScan(
        cache_root=Path("/hub"),
        models=[a1, a2, b1],  # deliberately NOT alphabetical — order contract
        hub_blobs=[BlobRef(path=Path("/hub/blobs/aa/aabb"), size=50_000,
                           refcount=2, shared=True, is_hub_blob=True)],
    )
    return scan


def build(qapp, scan) -> CacheTreeModel:
    m = CacheTreeModel()
    m.set_scan(scan)
    return m


def cell(index: QModelIndex, col: int) -> QModelIndex:
    """Cell ``col`` of the row ``index`` belongs to (sibling, not child)."""
    return index.sibling(index.row(), col)


def walk(model_: CacheTreeModel | CacheFilterProxy, parent=QModelIndex()):
    """Yield ``(depth, node_or_None, display)`` for every visible row."""
    out = []

    def rec(ix: QModelIndex, depth: int) -> None:
        for r in range(model_.rowCount(ix)):
            i2 = model_.index(r, 0, ix)
            node = model_.data(i2, USERROLE)
            if not isinstance(node, (RootNode, OrgNode, ModelNode, DetailNode, FileNode)):
                node = None
            out.append((depth, node, str(model_.data(i2, DISPLAY) or "")))
            rec(i2, depth + 1)

    rec(parent, 0)
    return out


def root_row(m: CacheTreeModel, root_id: str | None = None) -> QModelIndex:
    """Column-0 index of the first root row (or the one matching ``root_id``)."""
    for r in range(m.rowCount()):
        i = m.index(r, 0, QModelIndex())
        node = m.node_for(i)
        if isinstance(node, RootNode):
            if root_id is None or node.root.id == root_id:
                return i
    raise AssertionError(f"no root row {root_id!r}")


def org_row(m: CacheTreeModel, org: str, root_id: str | None = None) -> QModelIndex:
    """Column-0 index of an org row (searches the given/first root by default)."""
    roots = [root_row(m, root_id)] if root_id is not None else [
        m.index(r, 0, QModelIndex()) for r in range(m.rowCount())
    ]
    for rn in roots:
        for r in range(m.rowCount(rn)):
            i = m.index(r, 0, rn)
            node = m.node_for(i)
            if isinstance(node, OrgNode) and node.org == org:
                return i
    raise AssertionError(f"no org row {org!r}")


def run_tester_clean(model_: CacheTreeModel) -> None:
    """QAbstractItemModelTester in Warning mode; assert zero warnings/failures.

    Qt messages are captured with ``qInstallMessageHandler`` (they do not flow
    through Python ``warnings``), then filtered for tester/model diagnostics —
    the benign Fontconfig noise is ignored.
    """
    msgs: list[str] = []

    def handler(_type, _ctx, msg):
        msgs.append(str(msg))

    old = qInstallMessageHandler(handler)
    try:
        QAbstractItemModelTester(
            model_, QAbstractItemModelTester.FailureReportingMode.Warning
        )
        # exercise every public path while the tester is alive
        for depth, _node, _disp in walk(model_):
            pass
        root = QModelIndex()
        for r in range(model_.rowCount(root)):
            i = model_.index(r, 0, root)
            for c in range(COLUMN_COUNT):
                cc = cell(i, c)
                assert cc.isValid()
                for role in (DISPLAY, TOOLTIP, DECORATION, USERROLE,
                             CHECKSTATE, Qt.ItemDataRole.EditRole, SORT_ROLE,
                             Qt.ItemDataRole.TextAlignmentRole):
                    model_.data(cc, role)
                model_.flags(cc)
    finally:
        qInstallMessageHandler(old)
    bad = [
        m for m in msgs
        if "AbstractItemModelTester" in m or "QAbstractItemModel::" in m
    ]
    assert bad == [], f"model tester reported: {bad}"


# --------------------------------------------------------------------------- #
# req. 1/2 — columns & hierarchy
# --------------------------------------------------------------------------- #
def test_columns_and_header(qapp):
    m = build(qapp, CacheScan())
    assert m.columnCount() == COLUMN_COUNT == 6
    got = [m.headerData(c, Qt.Orientation.Horizontal) for c in range(COLUMN_COUNT)]
    assert got == list(COLUMNS) == [
        "Model / Node", "State", "Size", "Quantizations",
        "Storage & Symlinks", "Target Path / Mount",
    ]
    assert m.headerData(9, Qt.Orientation.Horizontal) is None
    assert m.headerData(0, Qt.Orientation.Vertical) is None


def test_two_org_hierarchy(qapp, shared_blob_cache):
    scan = scan_cache(shared_blob_cache.root)
    m = build(qapp, scan)
    # SP-13: root level is always present; legacy scan synthesises one root
    assert m.rowCount() == 1
    rn = root_row(m)
    assert isinstance(m.node_for(rn), RootNode)
    orgs = [m.node_for(m.index(r, 0, rn)).org for r in range(m.rowCount(rn))]
    assert sorted(orgs) == ["nokeepai", "unsloth"]
    unsloth = org_row(m, "unsloth")
    repos = sorted(
        m.node_for(m.index(r, 0, unsloth)).model.repo_id
        for r in range(m.rowCount(unsloth))
    )
    assert repos == ["unsloth/Qwen4-35B-A3B-GGUF", "unsloth/bge-small-en-v1.5"]


def group_index(m: CacheTreeModel, parent_idx: QModelIndex, kind: str):
    """Column-0 index of the child DetailNode whose ``group_kind`` matches."""
    for r in range(m.rowCount(parent_idx)):
        i = m.index(r, 0, parent_idx)
        node = m.node_for(i)
        if isinstance(node, DetailNode) and node.group_kind == kind:
            return i
    raise AssertionError(f"no {kind!r} group under row {parent_idx.row()}")


def test_detail_groups_order_and_files(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    mn = m.index_for_repo("acme/alpha")
    groups = [m.node_for(m.index(r, 0, mn)) for r in range(m.rowCount(mn))]
    assert all(isinstance(g, DetailNode) for g in groups)
    kinds = [g.group_kind for g in groups]
    # req. 2 order: snapshot(s) → problems → shared blobs
    assert kinds == sorted(kinds, key=["snapshot", "problems", "shared"].index)
    snap_idx = group_index(m, mn, "snapshot")
    snap = m.node_for(snap_idx)
    assert snap.title == "Snapshot deadbeef"
    kids = [m.node_for(m.index(r, 0, snap_idx)) for r in range(m.rowCount(snap_idx))]
    assert all(isinstance(k, FileNode) for k in kids)
    assert [k.entry.rel_path for k in kids] == ["w.gguf"]


def test_problems_and_shared_groups(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    mn = m.index_for_repo("acme/beta-x")
    kinds = {m.node_for(m.index(r, 0, mn)).group_kind
             for r in range(m.rowCount(mn))}
    assert "problems" in kinds and "shared" in kinds
    prob_idx = group_index(m, mn, "problems")
    row_text = m.data(m.index(0, 0, prob_idx), DISPLAY)
    assert "broken symlink" in row_text
    shared_idx = group_index(m, mn, "shared")
    blob_row = m.index(0, 0, shared_idx)
    title = m.data(blob_row, DISPLAY)
    tip = m.data(blob_row, TOOLTIP) or ""
    assert "/hub/blobs/aa/aabb" in title           # resolved blob path
    assert "refcount 2" in tip                     # + refcount (req. 2)


def test_multiple_snapshot_commits(qapp):
    f1 = file_entry("a.bin", commit="aaaa1111")
    f2 = file_entry("b.bin", commit="bbbb2222")
    scan = CacheScan(models=[model("o/m", snapshots=["aaaa1111", "bbbb2222"])])
    scan.models[0].files = [f1, f2]
    m = build(qapp, scan)
    mn = m.index_for_repo("o/m")
    titles = [m.data(m.index(r, 0, mn), DISPLAY) for r in range(m.rowCount(mn))]
    assert titles == ["Snapshot aaaa1111", "Snapshot bbbb2222"]


def test_subdirectory_files_map_to_their_commit(qapp):
    """Regression (live cache 2026-12-17): files under ``Q8_0/`` or ``MTP/``
    subdirectories belong to the *commit* group — the component right after
    ``snapshots`` — not to a bogus group named after the subdirectory."""
    f_sub = file_entry("Q8_0/shard-00001.gguf", commit="cccc3333")
    f_deep = file_entry("MTP/dflash-x.gguf", commit="dddd4444")
    m_entry = model("o/m", snapshots=["cccc3333", "dddd4444"])
    m_entry.files = [f_sub, f_deep]
    scan = CacheScan(models=[m_entry])
    m = build(qapp, scan)
    mn = m.index_for_repo("o/m")
    titles = [m.data(m.index(r, 0, mn), DISPLAY) for r in range(m.rowCount(mn))]
    assert titles == ["Snapshot cccc3333", "Snapshot dddd4444"]
    g1 = group_index(m, mn, "snapshot")
    # first snapshot group holds exactly the Q8_0/ file
    kids = [m.node_for(m.index(r, 0, g1)) for r in range(m.rowCount(g1))]
    assert [k.entry.rel_path for k in kids] == ["Q8_0/shard-00001.gguf"]


# --------------------------------------------------------------------------- #
# req. 2 — data() roles & flags
# --------------------------------------------------------------------------- #
def test_model_row_all_columns(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    mn = m.index_for_repo("badco/gamma")
    assert m.data(mn, DISPLAY) == "gamma"
    state_cell = cell(mn, 1)
    size_cell = cell(mn, 2)
    quant_cell = cell(mn, 3)
    tier_cell = cell(mn, 4)
    path_cell = cell(mn, 5)
    assert m.data(state_cell, DISPLAY) == "Partial"
    assert m.data(size_cell, DISPLAY).endswith("KiB")  # format_bytes output
    assert m.data(quant_cell, DISPLAY) == "BF16, Q4_K_M, FP16, F32"
    assert m.data(tier_cell, DISPLAY) == "UNKNOWN"      # default tier of hand-built scan
    node = m.node_for(mn)
    assert isinstance(node, ModelNode) and node.model is two_org_scan.models[2]
    assert m.data(mn, USERROLE) is node                 # UserRole = underlying node
    assert m.data(state_cell, SORT_ROLE) == 2           # PARTIAL severity (req. 6)
    assert m.data(size_cell, SORT_ROLE) == 300_000      # numeric size sort key
    tip = m.data(cell(mn, 2), TOOLTIP)
    assert "logical" in tip and "shared" in tip and "exclusive" in tip
    deco = m.data(mn, DECORATION)
    assert deco is not None and not deco.isNull()       # small colour swatch


def test_org_row_aggregates(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    org = org_row(m, "acme")  # alpha(50k complete) + beta-x(2M aborted)
    assert m.data(org, DISPLAY) == "acme"
    assert m.data(cell(org, 1), DISPLAY) == "Aborted"       # worst state
    tip = m.data(org, TOOLTIP) or ""
    assert "2 model(s)" in tip and "worst state: aborted" in tip
    total_cell = cell(org, 2)
    assert m.data(total_cell, SORT_ROLE) == 50_000 + 2_000_000
    assert m.data(cell(org, 1), SORT_ROLE) == 3             # ABORTED severity


def test_file_row_roles_and_chain_tooltip(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    snap = m.index(0, 0, m.index_for_repo("acme/alpha"))
    frow = m.index(0, 0, snap)
    entry = m.node_for(frow).entry
    assert m.data(frow, DISPLAY) == "w.gguf"
    label_cell = cell(frow, 4)
    assert m.data(label_cell, DISPLAY) == "1-hop"          # SymlinkChain.label (req. 2/10)
    tip = m.data(label_cell, TOOLTIP) or m.data(frow, TOOLTIP) or ""
    assert "hop 1:" in tip and "->" in tip                 # snapshot -> blob listing
    assert "/hub/blobs/aa/aabb" in tip and "exists" in tip
    assert m.data(cell(frow, 2), SORT_ROLE) == 50_000      # file size sorts numerically
    assert isinstance(m.node_for(frow), FileNode)


def test_flags_checkable_rules(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    rn = root_row(m)
    assert m.flags(rn) & FLAG_CHECKABLE and m.flags(rn) & FLAG_ENABLED
    for c in range(1, COLUMN_COUNT):
        assert not m.flags(cell(rn, c)) & FLAG_CHECKABLE
    org = org_row(m, "acme")
    f = m.flags(org)
    assert f & FLAG_CHECKABLE and f & FLAG_ENABLED and f & FLAG_SELECTABLE
    assert not f & FLAG_EDITABLE                            # never editable (req. 3)
    mn = m.index_for_repo("acme/alpha")
    assert m.flags(mn) & FLAG_CHECKABLE
    for c in range(1, COLUMN_COUNT):                        # checkbox on col 0 only
        assert not m.flags(cell(mn, c)) & FLAG_CHECKABLE
    snap = m.index(0, 0, mn)
    df = m.flags(snap)
    assert df & FLAG_ENABLED and df & FLAG_SELECTABLE
    assert not df & FLAG_CHECKABLE                          # detail rows read-only (req. 3)
    assert not df & FLAG_EDITABLE
    assert m.data(cell(snap, 0), CHECKSTATE) is None        # CheckStateRole col-0 only...
    assert m.data(mn, CHECKSTATE) in (Qt.CheckState.Unchecked, Qt.CheckState.Checked)
    # ...and even on col 0 the detail row reports no check state
    frow = m.index(0, 0, snap)
    assert m.data(frow, CHECKSTATE) is None


def test_checkstate_role_none_on_detail_columns(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    mn = m.index_for_repo("acme/alpha")
    snap = m.index(0, 0, mn)
    for c in range(COLUMN_COUNT):
        assert m.data(cell(snap, c), CHECKSTATE) is None


# --------------------------------------------------------------------------- #
# req. 3 — tri-state propagation
# --------------------------------------------------------------------------- #
def test_org_check_propagates_down(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    org = org_row(m, "acme")
    emitted: list[tuple] = []
    m.dataChanged.connect(lambda top, bottom, roles=None: emitted.append((top, bottom)))
    assert m.setData(org, Qt.CheckState.Checked, CHECKSTATE) is True
    a1 = m.index_for_repo("acme/alpha")
    a2 = m.index_for_repo("acme/beta-x")
    assert m.data(a1, CHECKSTATE) == Qt.CheckState.Checked
    assert m.data(a2, CHECKSTATE) == Qt.CheckState.Checked
    assert sorted(x.repo_id for x in m.checked_models()) == ["acme/alpha", "acme/beta-x"]
    # the org row and both model rows emitted dataChanged (col 0 check state)
    assert len(emitted) >= 3


def test_uncheck_one_model_makes_org_partial(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    m.set_checked(["acme/alpha", "acme/beta-x"])
    org = org_row(m, "acme")
    assert m.data(org, CHECKSTATE) == Qt.CheckState.Checked
    m.setData(m.index_for_repo("acme/alpha"), Qt.CheckState.Unchecked, CHECKSTATE)
    assert m.data(org, CHECKSTATE) == Qt.CheckState.PartiallyChecked  # req. 3
    assert [x.repo_id for x in m.checked_models()] == ["acme/beta-x"]
    # checking both again restores Checked
    m.set_checked(["acme/alpha", "acme/beta-x"])
    assert m.data(org, CHECKSTATE) == Qt.CheckState.Checked


def test_partially_checked_never_stored(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    mn = m.index_for_repo("acme/alpha")
    before = m.data(mn, CHECKSTATE)
    assert m.setData(mn, Qt.PartiallyChecked, CHECKSTATE) is False
    assert m.data(mn, CHECKSTATE) == before
    org = org_row(m, "acme")
    assert m.setData(org, Qt.PartiallyChecked, CHECKSTATE) is False  # computed only
    assert m.data(org, CHECKSTATE) == Qt.CheckState.Unchecked


def test_setdata_rejects_other_roles_and_rows(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    mn = m.index_for_repo("acme/alpha")
    assert m.setData(mn, "x", Qt.ItemDataRole.EditRole) is False   # read-only model
    snap = m.index(0, 0, mn)
    assert m.setData(snap, Qt.CheckState.Checked, CHECKSTATE) is False  # detail row
    assert not m.node_for(QModelIndex())


# --------------------------------------------------------------------------- #
# req. 4/5 — API surface
# --------------------------------------------------------------------------- #
def test_checked_models_order_is_scan_order(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    m.check_all()
    assert [x.repo_id for x in m.checked_models()] == [
        mm.repo_id for mm in two_org_scan.models
    ]  # insertion order of scan.models (not alphabetical)


def test_check_models_predicate(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    m.check_models(lambda mm: mm.state is not CacheState.COMPLETE)
    assert sorted(x.repo_id for x in m.checked_models()) == ["acme/beta-x", "badco/gamma"]
    org = org_row(m, "acme")
    assert m.data(org, CHECKSTATE) == Qt.CheckState.PartiallyChecked
    m.clear_checks()
    assert m.checked_models() == []
    assert m.stats()["checked_count"] == 0
    m.check_all()
    assert m.stats()["checked_count"] == 3


def test_set_checked_replaces_and_ignores_unknown(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    m.set_checked(["acme/alpha", "does/not-exist"])
    assert [x.repo_id for x in m.checked_models()] == ["acme/alpha"]
    m.set_checked(["badco/gamma"])
    assert [x.repo_id for x in m.checked_models()] == ["badco/gamma"]  # replace, not add


def test_set_scan_preserves_checks_by_repo(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    resets: list[str] = []
    m.modelAboutToBeReset.connect(lambda: resets.append("about"))
    m.modelReset.connect(lambda: resets.append("reset"))
    m.set_checked(["acme/alpha", "badco/gamma"])
    # a *different* scan object (e.g. a rescan) — nodes must be rebuilt, not reused
    scan2 = CacheScan(
        cache_root=Path("/hub2"),
        models=[model("acme/alpha"), model("acme/beta-x"), model("badco/gamma")],
    )
    old_nodes = [m.node_for(m.index(r, 0)) for r in range(m.rowCount())]
    m.set_scan(scan2)
    assert resets == ["about", "reset"]           # req. 5 reset signals
    assert m.scan is scan2
    new_nodes = [m.node_for(m.index(r, 0)) for r in range(m.rowCount())]
    assert all(a is not b for a, b in zip(old_nodes, new_nodes))  # rebuilt (risks note)
    assert sorted(x.repo_id for x in m.checked_models()) == ["acme/alpha", "badco/gamma"]


def test_stats_and_lookup_api(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    empty = m.stats()
    assert {k: empty[k] for k in ("checked_count", "total_models", "checked_bytes",
                                  "checked_exclusive_bytes")} == {
        "checked_count": 0, "total_models": 3,
        "checked_bytes": 0, "checked_exclusive_bytes": 0,
    }
    assert empty["by_root"] == {LEGACY_ROOT_ID: {
        "checked_count": 0, "total_models": 3,
        "checked_bytes": 0, "checked_exclusive_bytes": 0,
    }}
    m.set_checked(["acme/alpha", "badco/gamma"])
    st = m.stats()
    assert st["checked_count"] == 2
    assert st["checked_bytes"] == 50_000 + 300_000          # logical sums (req. 4)
    assert st["by_root"][LEGACY_ROOT_ID]["checked_count"] == 2
    idx = m.index_for_repo("acme/beta-x")
    assert idx.isValid()
    assert isinstance(m.node_for(idx), ModelNode)
    assert not m.index_for_repo("nope/nope").isValid()
    # SP-13 lookup API on the synthesised legacy root
    assert m.root_ids() == [LEGACY_ROOT_ID]
    assert m.index_for_root(LEGACY_ROOT_ID) == root_row(m)
    assert not m.index_for_root("nope").isValid()
    key = model_key(two_org_scan.models[0])
    assert key == (LEGACY_ROOT_ID, "acme/alpha")
    assert m.index_for_key(key) == m.index_for_repo("acme/alpha")
    assert [x.repo_id for x in m.models_in_root(LEGACY_ROOT_ID)] == [
        "acme/alpha", "acme/beta-x", "badco/gamma"]
    assert m.checked_keys() == [(LEGACY_ROOT_ID, "acme/alpha"),
                                (LEGACY_ROOT_ID, "badco/gamma")]
    assert {k: [x.repo_id for x in v] for k, v in m.checked_models_by_root().items()} == {
        LEGACY_ROOT_ID: ["acme/alpha", "badco/gamma"],
    }


def test_empty_scan_builds_empty_model(qapp):
    m = build(qapp, CacheScan())
    # SP-13 req. 1: a legacy scan still synthesises exactly one root row
    assert m.rowCount() == 1 and m.columnCount() == COLUMN_COUNT
    rn = root_row(m)
    assert isinstance(m.node_for(rn), RootNode)
    assert m.rowCount(rn) == 0
    assert m.scan is not None
    assert m.checked_models() == [] and m.stats()["total_models"] == 0
    m.set_scan(None)  # None is tolerated (empty tree, no crash)
    assert m.rowCount() == 0


# --------------------------------------------------------------------------- #
# req. 6/7 — proxy: search, recursive accept, state filter, sorting
# --------------------------------------------------------------------------- #
def test_proxy_filter_text_model_and_files(qapp, shared_blob_cache):
    scan = scan_cache(shared_blob_cache.root)
    m = build(qapp, scan)
    proxy = CacheFilterProxy()
    proxy.setSourceModel(m)
    proxy.set_search_text("Q8_0")  # case-insensitive: matches via quant + file names
    rows = walk(proxy)
    visible_orgs = {n.org for d, n, _ in rows if isinstance(n, OrgNode)}
    assert visible_orgs == {"unsloth", "nokeepai"}
    visible_models = {
        n.model.repo_id for _, n, _ in rows if isinstance(n, ModelNode)
    }
    assert visible_models == {
        "unsloth/Qwen4-35B-A3B-GGUF", "nokeepai/Qwen4-35B-A3B-Unbound-GGUF",
    }  # bge has no Q8_0 anywhere → hidden
    files = [n.entry.rel_path for _, n, _ in rows if isinstance(n, FileNode)]
    assert files and all("q8_0" in f.casefold() for f in files)  # only matching files shown
    proxy.set_search_text("")
    assert len(walk(proxy)) == len(walk(m))            # clearing restores everything
    proxy.set_search_text("zzz-no-such-thing")
    assert walk(proxy) == []                           # nothing matches → empty tree


def test_proxy_org_accepted_by_descendant_only(qapp, shared_blob_cache):
    scan = scan_cache(shared_blob_cache.root)
    m = build(qapp, scan)
    proxy = CacheFilterProxy()
    proxy.setSourceModel(m)
    proxy.set_search_text("dflash")  # only inside a deep file path of the Qwen model
    root_parent = QModelIndex()
    root_idx = m.index(0, 0, root_parent)   # synthesised legacy root

    def org_source_row(org: str) -> int:
        for r in range(m.rowCount(root_idx)):
            node = m.node_for(m.index(r, 0, root_idx))
            if isinstance(node, OrgNode) and node.org == org:
                return r
        raise AssertionError(org)

    assert proxy.filterAcceptsRow(0, root_parent) is True               # via descendant
    assert proxy.filterAcceptsRow(org_source_row("unsloth"), root_idx) is True
    assert proxy.filterAcceptsRow(org_source_row("nokeepai"), root_idx) is False
    visible = {n.model.repo_id for _, n, _ in walk(proxy) if isinstance(n, ModelNode)}
    assert visible == {"unsloth/Qwen4-35B-A3B-GGUF"}


def test_proxy_state_filter_hide_mode(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    proxy = CacheFilterProxy()
    proxy.setSourceModel(m)
    full_rows = len(walk(proxy))
    proxy.set_state_filter({CacheState.ABORTED})
    assert len(walk(proxy)) == full_rows               # default: highlight-only (req. 6)
    assert proxy.hide_filtered is False
    proxy.set_hide_filtered(True)
    rows = walk(proxy)
    orgs = {n.org for _, n, _ in rows if isinstance(n, OrgNode)}
    models = {n.model.repo_id for _, n, _ in rows if isinstance(n, ModelNode)}
    assert orgs == {"acme"}                            # only the aborted model's org
    assert models == {"acme/beta-x"}
    assert any(d == 3 and t.startswith("Problems") for d, n, t in rows if isinstance(n, DetailNode))
    proxy.set_hide_filtered(False)
    proxy.set_state_filter(set())                      # empty set = all (req. 6)
    assert len(walk(proxy)) == full_rows
    # state_matches helper for SP-06 highlighting
    proxy.set_state_filter({CacheState.PARTIAL, CacheState.ABORTED})
    bad = m.index_for_repo("badco/gamma")
    good = m.index_for_repo("acme/alpha")
    assert proxy.state_matches(bad) is True
    assert proxy.state_matches(good) is False
    org = org_row(m, "acme")  # recursive: org matches when a descendant does
    assert proxy.state_matches(org) is True


def test_proxy_sort_size_numeric(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    proxy = CacheFilterProxy()
    proxy.setSourceModel(m)
    assert int(proxy.sortRole()) == SORT_ROLE          # req. 6 pins UserRole+1
    # fixture: acme{alpha 50k, beta-x 2M}, badco{gamma 300k}
    def root_models_and_sizes(p):
        """[(repo_id, org, sortsize)] for every visible model row."""
        out = []
        top = p.index(0, 0, QModelIndex())   # the synthesised root
        for r in range(p.rowCount(top)):
            oix = p.index(r, 0, top)
            onode = p.data(oix, USERROLE)
            for rr in range(p.rowCount(oix)):
                ch = p.index(rr, 0, oix)
                mn = p.data(ch, USERROLE)
                if isinstance(mn, ModelNode):
                    out.append((mn.model.repo_id,
                                onode.org if isinstance(onode, OrgNode) else None,
                                int(p.data(cell(ch, 2), SORT_ROLE))))
        return out

    def root_order(p):
        top = p.index(0, 0, QModelIndex())
        return [
            p.data(p.index(r, 0, top), USERROLE).org
            for r in range(p.rowCount(top))
        ]

    # ascending: each level sorts by its OWN keys — orgs by summed size
    # (badco 300k < acme 2.05M), models within an org numerically.
    proxy.sort(2, Qt.SortOrder.AscendingOrder)
    assert root_order(proxy) == ["badco", "acme"]
    seen = root_models_and_sizes(proxy)
    assert seen == [
        ("badco/gamma", "badco", 300_000),
        ("acme/alpha", "acme", 50_000),
        ("acme/beta-x", "acme", 2_000_000),
    ]  # req. 6: numeric — 300k sorts as a number, not the string "300000"

    # descending reverses both levels
    proxy.sort(2, Qt.SortOrder.DescendingOrder)
    assert root_order(proxy) == ["acme", "badco"]
    seen = root_models_and_sizes(proxy)
    assert seen == [
        ("acme/beta-x", "acme", 2_000_000),
        ("acme/alpha", "acme", 50_000),
        ("badco/gamma", "badco", 300_000),
    ]


def test_proxy_sort_state_severity(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    proxy = CacheFilterProxy()
    proxy.setSourceModel(m)
    proxy.sort(1, Qt.SortOrder.AscendingOrder)         # State column → severity (req. 6)

    def root_order():
        top = proxy.index(0, 0, QModelIndex())
        return [
            proxy.data(proxy.index(r, 0, top), USERROLE).org
            for r in range(proxy.rowCount(top))
        ]

    rows = []  # (repo_id, severity) over every model row, org by org
    top = proxy.index(0, 0, QModelIndex())
    for r in range(proxy.rowCount(top)):
        oix = proxy.index(r, 0, top)
        for rr in range(proxy.rowCount(oix)):
            ch = proxy.index(rr, 0, oix)
            mn = proxy.data(ch, USERROLE)
            if isinstance(mn, ModelNode):
                rows.append((mn.model.repo_id,
                             int(proxy.data(cell(ch, 1), SORT_ROLE))))
    # orgs sort by worst child severity: badco (PARTIAL=2) before acme (ABORTED=3)
    assert root_order() == ["badco", "acme"]
    # within acme: alpha COMPLETE(0) before beta-x ABORTED(3); gamma is PARTIAL(2)
    assert rows == [("badco/gamma", 2), ("acme/alpha", 0), ("acme/beta-x", 3)]
    # req. 6 severity ladder: COMPLETE < UNKNOWN < PARTIAL < ABORTED
    from hf_analyst.ui.tree_model import state_severity
    assert [state_severity(s) for s in
            (CacheState.COMPLETE, CacheState.UNKNOWN,
             CacheState.PARTIAL, CacheState.ABORTED)] == [0, 1, 2, 3]


def test_proxy_sort_strings_are_text(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    proxy = CacheFilterProxy()
    proxy.setSourceModel(m)
    proxy.sort(0, Qt.SortOrder.AscendingOrder)         # names: casefolded strings
    top = proxy.index(0, 0, QModelIndex())
    org = proxy.index(0, 0, top)                       # first org under the root
    names = []
    for r in range(proxy.rowCount(org)):
        child = proxy.index(r, 0, org)
        mn = proxy.data(child, USERROLE)
        if isinstance(mn, ModelNode):
            names.append(proxy.data(cell(child, 0), DISPLAY))
    assert names == sorted(names, key=str.casefold)    # "alpha-y" style ordering
    assert names[0].casefold() < names[-1].casefold()


def test_proxy_stats_independent_of_filter(qapp, two_org_scan):
    """Req. 7 — checked stats survive filtering (proxy never feeds stats())."""
    m = build(qapp, two_org_scan)
    proxy = CacheFilterProxy()
    proxy.setSourceModel(m)
    m.set_checked(["acme/alpha"])
    before = m.stats()
    assert {k: before[k] for k in ("checked_count", "total_models", "checked_bytes",
                                   "checked_exclusive_bytes")} == {
        "checked_count": 1, "total_models": 3,
        "checked_bytes": 50_000, "checked_exclusive_bytes": 50_000,
    }
    assert before["by_root"][LEGACY_ROOT_ID]["checked_count"] == 1
    proxy.set_search_text("gamma")                     # shows ONLY badco/gamma
    visible = [n.model.repo_id for _, n, _ in walk(proxy) if isinstance(n, ModelNode)]
    assert visible == ["badco/gamma"]                  # acme/alpha (checked!) is hidden
    after = m.stats()
    assert after == before and after["checked_count"] == 1
    assert after["checked_bytes"] == 50_000


# --------------------------------------------------------------------------- #
# acceptance — QAbstractItemModelTester (Warning mode), fixture + live cache
# --------------------------------------------------------------------------- #
def test_model_tester_shared_blob_fixture(qapp, shared_blob_cache):
    scan = scan_cache(shared_blob_cache.root)
    m = build(qapp, scan)
    run_tester_clean(m)


def test_model_tester_live_cache(qapp, real_cache):
    """Acceptance: tester clean on a *real* 121 GB-cache scan (read-only)."""
    scan = scan_cache(real_cache)
    assert len(scan.models) >= 1
    m = build(qapp, scan)
    run_tester_clean(m)
    # spot-check the known live layout (SP-04 baseline): shared blob group exists
    qwen = m.index_for_repo("unsloth/Qwen4-35B-A3B-GGUF")
    assert qwen.isValid()
    groups = [
        m.node_for(m.index(r, 0, qwen)).group_kind
        for r in range(m.rowCount(qwen))
    ]
    assert "snapshot" in groups


def test_model_tester_two_org_fixture(qapp, two_org_scan):
    """Tester also clean on checked + filtered hand-built tree."""
    m = build(qapp, two_org_scan)
    m.check_models(lambda mm: mm.state is not CacheState.COMPLETE)
    proxy = CacheFilterProxy()
    proxy.setSourceModel(m)
    proxy.set_search_text("q")
    run_tester_clean(m)  # tester exercises the SOURCE model; proxy just mapped views


# --------------------------------------------------------------------------- #
# SP-13 — multi-root tree: fixture, root rows, tri-state, keys, folder layout
# --------------------------------------------------------------------------- #
@pytest.fixture
def multi_root_scan(shared_blob_cache, unsloth_models, lmstudio_models,
                    external_hf_cache, generic_models):
    """5-root scan: HF shared-blob, Unsloth, LM Studio, external HF, models folder."""
    roots = [
        make_root(RootKind.HF_CACHE, shared_blob_cache.root, source="test"),
        make_root(RootKind.UNSLOTH, unsloth_models, source="test"),
        make_root(RootKind.LMSTUDIO, lmstudio_models, source="test"),
        make_root(RootKind.HF_CACHE_EXTERNAL, external_hf_cache.root, source="test"),
        make_root(RootKind.MODELS_FOLDER, generic_models, source="test"),
    ]
    scan = scan_roots(roots)
    return scan, roots


def _root_by_kind(scan, kind):
    return next(r for r in scan.roots if r.kind is kind)


def test_legacy_scan_synthesises_one_root(qapp, two_org_scan):
    """SP-13 req. 1 — a scan without ``roots`` gets exactly one synthesised root."""
    assert two_org_scan.roots == []
    m = build(qapp, two_org_scan)
    assert m.rowCount() == 1
    rn = m.node_for(m.index(0, 0))
    assert isinstance(rn, RootNode)
    r = rn.root
    assert r.id == LEGACY_ROOT_ID == "hf-main"
    assert r.kind is RootKind.HF_CACHE
    assert r.path == Path("/hub")
    assert r.label == "Hugging Face cache"
    assert r.display_name == "Hugging Face cache"
    assert r.layout is LayoutKind.HF_HUB
    assert r.source == two_org_scan.source
    assert r.model_count == len(two_org_scan.models) == 3
    assert r.total_unique_bytes == two_org_scan.total_unique_bytes
    assert r.total_logical_bytes == two_org_scan.total_logical_bytes
    assert r.read_only is two_org_scan.read_only
    assert r.mount is two_org_scan.mount
    # no disk access: exists reflects path presence only
    assert not Path("/hub").exists()
    assert r.exists is True
    # orgs sit beneath the root, unchanged order
    orgs = [m.node_for(m.index(i, 0, m.index(0, 0))).org for i in range(m.rowCount(m.index(0, 0)))]
    assert orgs == ["acme", "badco"]
    assert m.root_ids() == ["hf-main"]


def test_multi_root_hierarchy_row_counts(qapp, multi_root_scan):
    scan, roots = multi_root_scan
    m = build(qapp, scan)
    assert len(scan.roots) == 5
    assert m.rowCount() == len(scan.roots) == 5
    assert [n.root.id for n in m.root_nodes] == [r.id for r in scan.roots]
    assert m.root_ids() == [r.id for r in scan.roots]
    # top level rows are RootNodes in scan order, each with ROOT_ID_ROLE
    for i, r in enumerate(scan.roots):
        idx = m.index(i, 0)
        node = m.node_for(idx)
        assert isinstance(node, RootNode)
        assert node.root is scan.roots[i]
        assert m.data(idx, ROOT_ID_ROLE) == r.id
    # every root has org/model descendants; counts agree with ModelRoot facts
    seen = [n.model for _, n, _ in walk(m) if isinstance(n, ModelNode)]
    assert len(seen) == len(scan.models)
    for r in scan.roots:
        idx = m.index_for_root(r.id)
        assert idx.isValid()
        orgs = [m.node_for(m.index(i, 0, idx)) for i in range(m.rowCount(idx))]
        assert orgs and all(isinstance(o, OrgNode) for o in orgs)
        assert len(m.models_in_root(r.id)) == r.model_count
        assert r.model_count > 0
    # flat folder model (no org) sits under the "(models)" org
    unsloth_root = _root_by_kind(scan, RootKind.UNSLOTH)
    org_names = [
        m.node_for(m.index(i, 0, m.index_for_root(unsloth_root.id))).org
        for i in range(m.rowCount(m.index_for_root(unsloth_root.id)))
    ]
    assert "(models)" in org_names
    assert "unsloth" in org_names  # publisher/model models group under the publisher
    flat = m.index_for_key((unsloth_root.id, "Llama-3.2-1B-Instruct"))
    assert flat.isValid()
    assert isinstance(m.node_for(flat.parent()), OrgNode)
    assert m.node_for(flat.parent()).org == "(models)"


def test_root_row_all_roles(qapp, multi_root_scan):
    from hf_analyst.scanner import format_bytes

    scan, _roots = multi_root_scan
    m = build(qapp, scan)
    lm = _root_by_kind(scan, RootKind.LMSTUDIO)
    idx = m.index_for_root(lm.id)
    node = m.node_for(idx)
    assert isinstance(node, RootNode) and node.root is lm
    assert m.data(idx, DISPLAY) == lm.display_name == "LM Studio models"
    assert m.data(idx, USERROLE) is node
    assert m.data(idx, ROOT_ID_ROLE) == lm.id
    assert m.data(idx, ROOT_ID_ROLE) is None or m.data(cell(idx, 2), ROOT_ID_ROLE) is None
    deco = m.data(idx, DECORATION)
    assert deco is not None and not deco.isNull()
    tip0 = m.data(idx, TOOLTIP) or ""
    assert str(lm.path) in tip0 and "lmstudio" in tip0
    assert "layout:" in tip0 and "source:" in tip0 and "models:" in tip0
    # state: worst descendant (Half-GGUF is PARTIAL)
    assert m.data(cell(idx, 1), DISPLAY) == "Partial"
    assert m.data(cell(idx, 1), SORT_ROLE) == 2
    assert "partial 1" in (m.data(cell(idx, 1), TOOLTIP) or "")
    # size: unique bytes + sort key; tooltip carries N models / unique / logical
    assert m.data(cell(idx, 2), DISPLAY) == format_bytes(lm.total_unique_bytes)
    assert m.data(cell(idx, 2), SORT_ROLE) == lm.total_unique_bytes
    tip2 = m.data(cell(idx, 2), TOOLTIP) or ""
    assert "2 models" in tip2 and "unique" in tip2 and "logical" in tip2
    # quants: distinct labels across models (up to 3 + overflow), sort = model count
    q3 = m.data(cell(idx, 3), DISPLAY)
    assert "Q4_K_M" in q3 and "Q4_K_S" in q3
    assert m.data(cell(idx, 3), SORT_ROLE) == len(m.models_in_root(lm.id))
    assert "Q4_K_M" in (m.data(cell(idx, 3), TOOLTIP) or "")
    # kind label in col 4 + layout tooltip
    assert m.data(cell(idx, 4), DISPLAY) == "LM Studio"
    tip4 = m.data(cell(idx, 4), TOOLTIP) or ""
    assert "layout" in tip4
    # path col 5
    assert m.data(cell(idx, 5), DISPLAY) == str(lm.path)
    tip5 = m.data(cell(idx, 5), TOOLTIP) or ""
    assert str(lm.path) in tip5 and "source" in tip5


def test_root_quants_overflow_and_empty_root(qapp):
    """Root col 3 shows at most 3 labels + ``+N``; empty roots show ''."""
    root = ModelRoot(id="r1", kind=RootKind.MODELS_FOLDER, path=Path("/models"),
                     layout=LayoutKind.FLAT, model_count=1, total_unique_bytes=10,
                     total_logical_bytes=10)
    empty = ModelRoot(id="r2", kind=RootKind.UNSLOTH, path=Path("/empty"),
                      layout=LayoutKind.FLAT, model_count=0)
    ro = ModelRoot(id="r3", kind=RootKind.HF_CACHE, path=Path("/ro"),
                   layout=LayoutKind.HF_HUB, read_only=True)
    m1 = ModelEntry(org="acme", name="m", root_id="r1", layout=LayoutKind.FLAT,
                    state=CacheState.COMPLETE, size_logical=10,
                    quantizations=["A1", "B2", "C3", "D4", "E5"])
    scan = CacheScan(models=[m1], roots=[root, empty, ro])
    m = build(qapp, scan)
    r1 = m.index_for_root("r1")
    assert m.data(cell(r1, 3), DISPLAY) == "A1, B2, C3, +2"
    assert m.data(cell(r1, 3), SORT_ROLE) == 1
    assert m.data(cell(r1, 3), TOOLTIP) == "A1, B2, C3, D4, E5"
    r2 = m.index_for_root("r2")
    assert m.data(cell(r2, 1), DISPLAY) == ""
    assert m.data(cell(r2, 2), DISPLAY) == ""
    assert m.data(cell(r2, 3), DISPLAY) == ""
    assert m.data(r2, CHECKSTATE) == Qt.CheckState.Unchecked
    assert m.data(cell(r2, 2), TOOLTIP) is None
    r3 = m.index_for_root("r3")
    assert m.data(cell(r3, 4), DISPLAY) == "HF · RO"
    assert "read-only" in (m.data(cell(r3, 4), TOOLTIP) or "")
    assert "read-only" in (m.data(r3, TOOLTIP) or "")


def test_root_tri_state_and_cross_root_independence(qapp, multi_root_scan):
    scan, _roots = multi_root_scan
    m = build(qapp, scan)
    hf = _root_by_kind(scan, RootKind.HF_CACHE)
    lm = _root_by_kind(scan, RootKind.LMSTUDIO)
    hf_idx = m.index_for_root(hf.id)
    lm_idx = m.index_for_root(lm.id)
    hf_models = m.models_in_root(hf.id)
    emitted: list[int] = []
    m.dataChanged.connect(lambda top, bottom, roles=None: emitted.append(top.row()))
    assert m.setData(hf_idx, Qt.CheckState.Checked, CHECKSTATE) is True
    for mm in hf_models:
        assert m.data(m.index_for_key(model_key(mm)), CHECKSTATE) == Qt.CheckState.Checked
    assert len(m.checked_models()) == len(hf_models)
    assert m.checked_models_by_root() == {hf.id: hf_models}
    # every org under the checked root is Checked
    for r in range(m.rowCount(hf_idx)):
        assert m.data(m.index(r, 0, hf_idx), CHECKSTATE) == Qt.CheckState.Checked
    # root row itself emitted dataChanged (column 0 check state)
    assert 0 in emitted
    # other root untouched
    assert m.data(lm_idx, CHECKSTATE) == Qt.CheckState.Unchecked
    assert all(x.root_id == hf.id for x in m.checked_models())
    # unchecking one model of a multi-model org makes root + that org PartiallyChecked
    target = next(x for x in hf_models if x.org == "unsloth")
    t_idx = m.index_for_key(model_key(target))
    assert m.setData(t_idx, Qt.CheckState.Unchecked, CHECKSTATE) is True
    assert m.data(hf_idx, CHECKSTATE) == Qt.CheckState.PartiallyChecked
    org_idx = t_idx.parent()
    assert m.data(org_idx, CHECKSTATE) == Qt.CheckState.PartiallyChecked
    # checking LM root leaves HF untouched; unchecking a root clears its models
    assert m.setData(lm_idx, Qt.CheckState.Checked, CHECKSTATE) is True
    assert m.data(hf_idx, CHECKSTATE) == Qt.CheckState.PartiallyChecked
    assert set(m.checked_models_by_root()) == {hf.id, lm.id}
    assert m.setData(hf_idx, Qt.CheckState.Unchecked, CHECKSTATE) is True
    assert m.data(hf_idx, CHECKSTATE) == Qt.CheckState.Unchecked
    assert all(x.root_id == lm.id for x in m.checked_models())
    # PartiallyChecked is rejected on roots too
    assert m.setData(lm_idx, Qt.CheckState.PartiallyChecked, CHECKSTATE) is False
    assert m.data(lm_idx, CHECKSTATE) == Qt.CheckState.Checked


def test_duplicate_repo_ids_two_roots_distinct_keys(qapp):
    def mk_root(rid, kind, total):
        return ModelRoot(id=rid, kind=kind, path=Path(f"/{rid}"), layout=LayoutKind.HF_HUB,
                         model_count=1, total_unique_bytes=total, total_logical_bytes=total)

    r1, r2 = mk_root("root-a", RootKind.HF_CACHE, 100), mk_root("root-b", RootKind.HF_CACHE_EXTERNAL, 200)
    m1 = model("acme/same", root_id="root-a", size_logical=100, state=CacheState.COMPLETE)
    m2 = model("acme/same", root_id="root-b", size_logical=200, state=CacheState.PARTIAL)
    m = build(qapp, CacheScan(models=[m1, m2], roots=[r1, r2]))
    assert model_key(m1) == ("root-a", "acme/same")
    assert model_key(m2) == ("root-b", "acme/same")
    a_idx = m.index_for_key(("root-a", "acme/same"))
    b_idx = m.index_for_key(("root-b", "acme/same"))
    assert a_idx.isValid() and b_idx.isValid() and a_idx != b_idx
    assert m.node_for(a_idx).model is m1 and m.node_for(b_idx).model is m2
    # legacy index_for_repo → first match across roots
    assert m.node_for(m.index_for_repo("acme/same")).model is m1
    # exact per-root check control
    m.set_checked_keys([("root-b", "acme/same")])
    assert m.checked_keys() == [("root-b", "acme/same")]
    assert m.checked_models() == [m2]
    assert m.data(m.index_for_root("root-a"), CHECKSTATE) == Qt.CheckState.Unchecked
    assert m.data(m.index_for_root("root-b"), CHECKSTATE) == Qt.CheckState.Checked
    # legacy set_checked matches the repo id across ALL roots
    m.set_checked(["acme/same"])
    assert m.checked_keys() == [("root-a", "acme/same"), ("root-b", "acme/same")]
    # checks survive set_scan by (root_id, repo_id), even with root order flipped
    m.set_checked_keys([("root-a", "acme/same")])
    m1b = model("acme/same", root_id="root-a", size_logical=100, state=CacheState.COMPLETE)
    m2b = model("acme/same", root_id="root-b", size_logical=200, state=CacheState.PARTIAL)
    m.set_scan(CacheScan(models=[m2b, m1b], roots=[
        mk_root("root-b", RootKind.HF_CACHE_EXTERNAL, 200),
        mk_root("root-a", RootKind.HF_CACHE, 100),
    ]))
    assert m.root_ids() == ["root-b", "root-a"]
    assert m.checked_keys() == [("root-a", "acme/same")]
    assert m.checked_models() == [m1b]
    assert m.data(m.index_for_root("root-b"), CHECKSTATE) == Qt.CheckState.Unchecked
    assert m.data(m.index_for_root("root-a"), CHECKSTATE) == Qt.CheckState.Checked
    # set_scan drops unknown keys silently
    m.set_checked_keys([("root-a", "acme/same"), ("nope", "x/y")])
    assert m.checked_keys() == [("root-a", "acme/same")]
    # stats by root
    st = m.stats()
    assert st["checked_count"] == 1 and st["total_models"] == 2
    assert st["checked_bytes"] == 100
    assert st["by_root"] == {
        "root-b": {"checked_count": 0, "total_models": 1,
                   "checked_bytes": 0, "checked_exclusive_bytes": 0},
        "root-a": {"checked_count": 1, "total_models": 1,
                   "checked_bytes": 100, "checked_exclusive_bytes": 100},
    }


def test_folder_model_files_detail_group(qapp, multi_root_scan):
    scan, _roots = multi_root_scan
    m = build(qapp, scan)
    lm = _root_by_kind(scan, RootKind.LMSTUDIO)
    idx = m.index_for_key((lm.id, "lmstudio-community/Qwen3-8B-GGUF"))
    assert idx.isValid()
    model_node = m.node_for(idx)
    assert model_node.model.layout is LayoutKind.PUBLISHER_MODEL
    groups = [m.node_for(m.index(r, 0, idx)) for r in range(m.rowCount(idx))]
    assert groups and isinstance(groups[0], DetailNode)
    assert groups[0].group_kind == "files"
    assert groups[0].title == "Files"
    assert "file(s) in" in (m.data(m.index(0, 0, idx), TOOLTIP) or "")
    kids = [m.node_for(m.index(r, 0, m.index(0, 0, idx))) for r in range(m.rowCount(m.index(0, 0, idx)))]
    assert all(isinstance(k, FileNode) for k in kids)
    rels = [k.entry.rel_path for k in kids]
    assert rels == sorted(rels)
    assert "Qwen3-8B-Q4_K_M.gguf" in rels
    # HF-layout models keep Snapshot groups (no Files group)
    hf = _root_by_kind(scan, RootKind.HF_CACHE)
    hf_idx = m.index_for_key((hf.id, "unsloth/bge-small-en-v1.5"))
    kinds = [m.node_for(m.index(r, 0, hf_idx)).group_kind for r in range(m.rowCount(hf_idx))]
    assert kinds and kinds[0] == "snapshot" and "files" not in kinds
    # folder model col 4 display carries the chain summary (real files → Real file)
    assert "REAL FILE" in m.data(cell(idx, 4), DISPLAY).upper()


def test_chain_summary_helper(qapp):
    def f(rel, status, hops=0):
        return FileEntry(
            rel_path=rel,
            chain=SymlinkChain(
                start=Path(f"/m/{rel}"),
                hops=[SymlinkHop(path=Path(f"/m/{rel}"), raw_target="x") for _ in range(hops)],
                final_target=Path("/m/final"), final_exists=status is not LinkStatus.BROKEN,
                status=status,
            ),
            size=1,
        )

    mk = lambda files: ModelEntry(org="o", name="m", files=files, layout=LayoutKind.FLAT)
    assert chain_summary([mk([])]) is None
    assert chain_summary([mk([f("a", LinkStatus.REAL)])]) == "Real file"
    assert chain_summary([mk([f("a", LinkStatus.REAL), f("b", LinkStatus.SYMLINK, 1)])]) == "1-hop"
    assert chain_summary([mk([f("a", LinkStatus.CASCADED, 2)])]) == "Cascaded (2-hop)"
    assert chain_summary([mk([f("a", LinkStatus.CASCADED, 2), f("b", LinkStatus.CASCADED, 3)])]) == "Cascaded (3-hop)"
    assert chain_summary([mk([f("a", LinkStatus.BROKEN, 1), f("b", LinkStatus.CASCADED, 2)])]) == "Broken"
    assert chain_summary([mk([f("a", LinkStatus.LOOP, 2)])]) == "Loop"
    assert chain_summary([mk([f("a", LinkStatus.DENIED, 1)])]) == "Denied"


def test_proxy_root_filter_and_search(qapp, multi_root_scan):
    scan, _roots = multi_root_scan
    m = build(qapp, scan)
    proxy = CacheFilterProxy()
    proxy.setSourceModel(m)
    lm = _root_by_kind(scan, RootKind.LMSTUDIO)
    hf = _root_by_kind(scan, RootKind.HF_CACHE)
    # no filter: all 5 roots
    assert proxy.rowCount(QModelIndex()) == 5
    # root filter: only the matching root subtree
    proxy.set_root_filter(lm.id)
    assert proxy.root_filter == lm.id
    rows = walk(proxy)
    roots_visible = [n for _, n, _ in rows if isinstance(n, RootNode)]
    assert len(roots_visible) == 1 and roots_visible[0].root.id == lm.id
    models_visible = {n.model.repo_id for _, n, _ in rows if isinstance(n, ModelNode)}
    assert models_visible == {"lmstudio-community/Qwen3-8B-GGUF", "lmstudio-community/Half-GGUF"}
    # clearing the root filter restores everything
    proxy.set_root_filter(None)
    assert proxy.rowCount(QModelIndex()) == 5
    assert len([n for _, n, _ in walk(proxy) if isinstance(n, ModelNode)]) == len(scan.models)
    # empty root hidden in filter mode
    proxy.set_root_filter("no-such-root")
    assert proxy.rowCount(QModelIndex()) == 0
    proxy.set_root_filter(None)
    # search text matches root display name / kind value / path
    proxy.set_search_text("lmstudio")
    rows = walk(proxy)
    roots_visible = [n for _, n, _ in rows if isinstance(n, RootNode)]
    assert [r.root.id for r in roots_visible] == [lm.id]
    models_visible = {n.model.repo_id for _, n, _ in rows if isinstance(n, ModelNode)}
    assert models_visible == {"lmstudio-community/Qwen3-8B-GGUF", "lmstudio-community/Half-GGUF"}
    # root search by display name / kind value / path fragment (synthetic roots,
    # so the sandbox tmp path cannot pollute the match)
    syn_roots = [
        ModelRoot(id="s-hf", kind=RootKind.HF_CACHE, path=Path("/srv/hf"),
                  layout=LayoutKind.HF_HUB, model_count=1, total_unique_bytes=1),
        ModelRoot(id="s-un", kind=RootKind.UNSLOTH, path=Path("/srv/studio"),
                  layout=LayoutKind.FLAT, model_count=1, total_unique_bytes=1),
        ModelRoot(id="s-lm", kind=RootKind.LMSTUDIO, path=Path("/srv/lm"),
                  layout=LayoutKind.PUBLISHER_MODEL, model_count=1, total_unique_bytes=1),
    ]
    syn_models = [
        ModelEntry(org="o", name=n, repo_id=n, root_id=rid, layout=lk,
                   state=CacheState.COMPLETE, size_logical=1)
        for rid, n, lk in (("s-hf", "hf-m", LayoutKind.HF_HUB),
                           ("s-un", "un-m", LayoutKind.FLAT),
                           ("s-lm", "lm-m", LayoutKind.PUBLISHER_MODEL))
    ]
    m2 = build(qapp, CacheScan(models=syn_models, roots=syn_roots))
    p2 = CacheFilterProxy()
    p2.setSourceModel(m2)
    p2.set_search_text("unsloth")   # kind value + display name
    assert [n.root.id for _, n, _ in walk(p2) if isinstance(n, RootNode)] == ["s-un"]
    p2.set_search_text("LM Studio")  # display name
    assert [n.root.id for _, n, _ in walk(p2) if isinstance(n, RootNode)] == ["s-lm"]
    p2.set_search_text("/srv/hf")    # path fragment
    assert [n.root.id for _, n, _ in walk(p2) if isinstance(n, RootNode)] == ["s-hf"]
    # model-level search still works (Q8_0 quants/files)
    proxy.set_search_text("Q8_0")
    models_visible = {n.model.repo_id for _, n, _ in walk(proxy) if isinstance(n, ModelNode)}
    assert "unsloth/Qwen4-35B-A3B-GGUF" in models_visible
    assert "nokeepai/Qwen4-35B-A3B-Unbound-GGUF" in models_visible
    assert "lmstudio-community/Qwen3-8B-GGUF" not in models_visible
    # search + root filter compose (AND)
    proxy.set_root_filter(hf.id)
    proxy.set_search_text("Q8_0")
    models_visible = {n.model.repo_id for _, n, _ in walk(proxy) if isinstance(n, ModelNode)}
    assert models_visible == {
        "unsloth/Qwen4-35B-A3B-GGUF", "nokeepai/Qwen4-35B-A3B-Unbound-GGUF",
    }
    proxy.set_root_filter(lm.id)
    assert walk(proxy) == []   # LM Studio has no Q8_0 match → AND gives nothing
    # state hide-mode still applies with root filter
    proxy.set_search_text("")
    proxy.set_hide_filtered(True)
    proxy.set_state_filter({CacheState.PARTIAL})
    models_visible = {n.model.repo_id for _, n, _ in walk(proxy) if isinstance(n, ModelNode)}
    assert models_visible == {"lmstudio-community/Half-GGUF"}
    proxy.set_hide_filtered(False)
    proxy.set_state_filter(set())
    proxy.set_root_filter(None)
    assert len([n for _, n, _ in walk(proxy) if isinstance(n, ModelNode)]) == len(scan.models)


def test_proxy_root_sorting(qapp):
    def root(rid, kind, total, state_models):
        return ModelRoot(id=rid, kind=kind, path=Path(f"/{rid}"), layout=LayoutKind.FLAT,
                         model_count=len(state_models), total_unique_bytes=total,
                         total_logical_bytes=total)

    def mod(rid, name, state, size):
        return ModelEntry(org="", name=name, repo_id=name, root_id=rid, layout=LayoutKind.FLAT,
                          state=state, size_logical=size)

    roots = [
        root("r-models", RootKind.MODELS_FOLDER, 50, ["m"]),
        root("r-ext", RootKind.HF_CACHE_EXTERNAL, 400, ["e"]),
        root("r-lm", RootKind.LMSTUDIO, 100, ["l1", "l2"]),
        root("r-hf", RootKind.HF_CACHE, 300, ["h"]),
        root("r-unsloth", RootKind.UNSLOTH, 200, ["u"]),
    ]
    models = [
        mod("r-models", "m", CacheState.COMPLETE, 50),
        mod("r-ext", "e", CacheState.ABORTED, 400),
        mod("r-lm", "l1", CacheState.PARTIAL, 60),
        mod("r-lm", "l2", CacheState.COMPLETE, 40),
        mod("r-hf", "h", CacheState.PARTIAL, 300),
        mod("r-unsloth", "u", CacheState.UNKNOWN, 200),
    ]
    m = build(qapp, CacheScan(models=models, roots=roots))
    proxy = CacheFilterProxy()
    proxy.setSourceModel(m)

    def top_ids():
        return [proxy.data(proxy.index(r, 0, QModelIndex()), ROOT_ID_ROLE)
                for r in range(proxy.rowCount(QModelIndex()))]

    # name/string sort → kind order: HF, UNSLOTH, LMSTUDIO, HF_CACHE_EXTERNAL, MODELS_FOLDER
    proxy.sort(0, Qt.SortOrder.AscendingOrder)
    assert top_ids() == ["r-hf", "r-unsloth", "r-lm", "r-ext", "r-models"]
    # size sort → numeric total_unique_bytes
    proxy.sort(2, Qt.SortOrder.AscendingOrder)
    assert top_ids() == ["r-models", "r-lm", "r-unsloth", "r-hf", "r-ext"]
    proxy.sort(2, Qt.SortOrder.DescendingOrder)
    assert top_ids() == ["r-ext", "r-hf", "r-unsloth", "r-lm", "r-models"]
    # state sort → aggregate severity (COMPLETE < UNKNOWN < PARTIAL < ABORTED);
    # r-hf and r-lm tie at PARTIAL (same key → either order is valid)
    proxy.sort(1, Qt.SortOrder.AscendingOrder)
    ids = top_ids()
    assert ids[0] == "r-models" and ids[1] == "r-unsloth" and ids[4] == "r-ext"
    assert set(ids[2:4]) == {"r-hf", "r-lm"}


def test_model_tester_multi_root(qapp, multi_root_scan):
    scan, _roots = multi_root_scan
    m = build(qapp, scan)
    run_tester_clean(m)


def test_model_tester_legacy_single_root(qapp, two_org_scan):
    m = build(qapp, two_org_scan)
    run_tester_clean(m)
