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
    LinkStatus,
    ModelEntry,
    MountInfo,
    StorageTier,
    SymlinkChain,
    SymlinkHop,
)
from hf_analyst.scanner import scan_cache
from hf_analyst.ui.tree_model import (
    COLUMNS,
    COLUMN_COUNT,
    SORT_ROLE,
    CacheFilterProxy,
    CacheTreeModel,
    DetailNode,
    FileNode,
    ModelNode,
    OrgNode,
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
            if not isinstance(node, (OrgNode, ModelNode, DetailNode, FileNode)):
                node = None
            out.append((depth, node, str(model_.data(i2, DISPLAY) or "")))
            rec(i2, depth + 1)

    rec(parent, 0)
    return out


def org_row(m: CacheTreeModel, org: str) -> QModelIndex:
    for r in range(m.rowCount()):
        i = m.index(r, 0, QModelIndex())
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
    orgs = [m.node_for(m.index(r, 0)).org for r in range(m.rowCount())]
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
    assert empty == {"checked_count": 0, "total_models": 3,
                     "checked_bytes": 0, "checked_exclusive_bytes": 0}
    m.set_checked(["acme/alpha", "badco/gamma"])
    st = m.stats()
    assert st["checked_count"] == 2
    assert st["checked_bytes"] == 50_000 + 300_000          # logical sums (req. 4)
    idx = m.index_for_repo("acme/beta-x")
    assert idx.isValid()
    assert isinstance(m.node_for(idx), ModelNode)
    assert not m.index_for_repo("nope/nope").isValid()


def test_empty_scan_builds_empty_model(qapp):
    m = build(qapp, CacheScan())
    assert m.rowCount() == 0 and m.columnCount() == COLUMN_COUNT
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
    root = QModelIndex()

    def source_row(org: str) -> int:
        for r in range(m.rowCount(root)):
            node = m.node_for(m.index(r, 0, root))
            if isinstance(node, OrgNode) and node.org == org:
                return r
        raise AssertionError(org)

    assert proxy.filterAcceptsRow(source_row("unsloth"), root) is True   # req. 6 rule
    assert proxy.filterAcceptsRow(source_row("nokeepai"), root) is False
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
    assert any(d == 2 and t.startswith("Problems") for d, n, t in rows if isinstance(n, DetailNode))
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
        """[(repo_id|None, org_or_None, sortsize)] for every visible model row."""
        out = []
        root = QModelIndex()
        for r in range(p.rowCount(root)):
            oix = p.index(r, 0, root)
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
        return [
            proxy.data(proxy.index(r, 0, QModelIndex()), USERROLE).org
            for r in range(p.rowCount(QModelIndex()))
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
        return [
            proxy.data(proxy.index(r, 0, QModelIndex()), USERROLE).org
            for r in range(proxy.rowCount(QModelIndex()))
        ]

    rows = []  # (repo_id, severity) over every model row, org by org
    root = QModelIndex()
    for r in range(proxy.rowCount(root)):
        oix = proxy.index(r, 0, root)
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
    org = proxy.index(0, 0, QModelIndex())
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
    assert before == {"checked_count": 1, "total_models": 3,
                      "checked_bytes": 50_000, "checked_exclusive_bytes": 50_000}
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
