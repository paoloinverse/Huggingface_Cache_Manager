"""SP-05 acceptance tests — :mod:`hf_analyst.ui.delegates` (run offscreen).

Paints every delegate onto a 400×60 ``QImage`` for each state/tier/chain
combination and asserts *no exception* + *changed pixels* (req. acceptance #5),
plus selection-background handling, widget-free options, two-line ``sizeHint``
heights, the palette constants/glyph helpers, ``format_bytes``-based text
helpers and None-data safety (req. 13).
"""
from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QModelIndex, QRect, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtWidgets import QApplication, QStyle, QStyleOptionViewItem

from hf_analyst.models import (
    CacheScan,
    CacheState,
    FileEntry,
    LayoutKind,
    LinkStatus,
    ModelEntry,
    ModelRoot,
    RootKind,
    StorageTier,
    SymlinkChain,
    SymlinkHop,
)
from hf_analyst.scanner import format_bytes
from hf_analyst.ui import delegates as dg
from hf_analyst.ui.delegates import (
    AMBER,
    BLUE,
    CYAN,
    GREEN,
    GREY,
    ORANGE,
    PURPLE,
    RED,
    QuantDelegate,
    SizeDelegate,
    StateBadgeDelegate,
    StorageDelegate,
)
from hf_analyst.ui.tree_model import CacheTreeModel, FileNode, ModelNode

DISPLAY = Qt.ItemDataRole.DisplayRole
TOOLTIP = Qt.ItemDataRole.ToolTipRole


# --------------------------------------------------------------------------- #
# fixtures & paint helpers
# --------------------------------------------------------------------------- #
def _chain_file(rel: str, status: LinkStatus, *, hops=0) -> FileEntry:
    start = Path(f"/hub/models--acme--x/snapshots/deadbeef/{rel}")
    chain = SymlinkChain(
        start=start,
        hops=[SymlinkHop(path=start, raw_target=f"../../blobs/h{i}") for i in range(hops)],
        final_target=Path("/hub/blobs/aa/final") if status is not LinkStatus.BROKEN else None,
        final_exists=status is not LinkStatus.BROKEN,
        status=status,
    )
    return FileEntry(rel_path=rel, snapshot_path=start, chain=chain, size=2048)


@pytest.fixture
def painted(qapp):
    """Scan covering every state × tier × chain-status combination + model."""
    states = [
        ("acme/complete-hot", CacheState.COMPLETE, StorageTier.HOT),
        ("acme/partial-cold", CacheState.PARTIAL, StorageTier.COLD),
        ("acme/aborted-other", CacheState.ABORTED, StorageTier.OTHER),
        ("badco/unknown-x", CacheState.UNKNOWN, StorageTier.UNKNOWN),
    ]
    models = []
    for repo, state, tier in states:
        org, _, name = repo.partition("/")
        m = ModelEntry(
            org=org, name=name, state=state, storage_tier=tier,
            size_logical=3 * 1024**3, size_shared=1024**3 if tier is StorageTier.HOT else 0,
            quantizations=["Q8_0", "Q4_K_M", "BF16", "FP16"] if state is CacheState.COMPLETE
            else ["BF16"],
            primary_quant="BF16" if state is not CacheState.COMPLETE else "Q8_0",
        )
        models.append(m)
    # external-symlink model (cyan chip + tooltip contract, req. 10)
    ext = ModelEntry(org="extco", name="moved", state=CacheState.COMPLETE,
                     storage_tier=StorageTier.COLD, external_symlink=True,
                     real_path=Path("/mnt/cold/models--extco--moved"), size_logical=42)
    models.append(ext)
    # one file row per chain status (labels & colours, req. 10)
    files_model = ModelEntry(org="acme", name="files", state=CacheState.COMPLETE,
                             snapshots=["deadbeef"])
    files_model.files = [
        _chain_file("real.dat", LinkStatus.REAL),
        _chain_file("one.gguf", LinkStatus.SYMLINK, hops=1),
        _chain_file("casc.gguf", LinkStatus.CASCADED, hops=2),
        _chain_file("broken.gguf", LinkStatus.BROKEN, hops=1),
        _chain_file("loop.gguf", LinkStatus.LOOP, hops=3),
    ]
    models.append(files_model)
    scan = CacheScan(cache_root=Path("/hub"), models=models)
    model = CacheTreeModel()
    model.set_scan(scan)
    return model, {repo: repo for repo, _s, _t in states}


def paint(delegate, index, *, selected=False, size=(400, 60)) -> QImage:
    """Paint onto a white 400×60 image exactly like an offscreen view would."""
    img = QImage(size[0], size[1], QImage.Format.Format_RGB32)
    img.fill(QColor("white"))
    opt = QStyleOptionViewItem()
    opt.rect = QRect(0, 0, size[0], size[1])
    f = QFont()
    f.setPixelSize(12)
    opt.font = f
    opt.palette = QApplication.instance().palette()
    if selected:
        opt.state |= QStyle.State.State_Selected
    painter = QPainter(img)
    try:
        delegate.paint(painter, opt, index)
    finally:
        painter.end()
    return img


def painted_pixels(img: QImage) -> int:
    """Count sampled non-white pixels (4-px grid — fast and deterministic)."""
    n = 0
    for y in range(0, img.height(), 4):
        for x in range(0, img.width(), 4):
            if img.pixelColor(x, y) != QColor("white"):
                n += 1
    return n


def col(index, c):
    return index.sibling(index.row(), c)


def _invalid_index() -> "QModelIndex":
    return QModelIndex()


def find_node(model: CacheTreeModel, repo_id: str | None = None,
              rel_path: str | None = None):
    """Column-0 index of a model row by ``repo_id`` or a file row by ``rel_path``."""

    def rec(parent):
        for r in range(model.rowCount(parent)):
            i = model.index(r, 0, parent)
            node = model.node_for(i)
            if repo_id and isinstance(node, ModelNode) and node.model.repo_id == repo_id:
                return i
            if rel_path and isinstance(node, FileNode) and node.entry.rel_path == rel_path:
                return i
            got = rec(i)
            if got.isValid():
                return got
        return _invalid_index()

    idx = rec(_invalid_index())  # root parent = invalid index
    assert idx.isValid(), f"not found: repo={repo_id!r} file={rel_path!r}"
    return idx


# --------------------------------------------------------------------------- #
# palette constants & helpers (req. 8)
# --------------------------------------------------------------------------- #
def test_palette_constants_exact():
    assert (GREEN, AMBER, RED, BLUE, ORANGE, CYAN) == (
        "#2ECC71", "#F39C12", "#E74C3C", "#3498DB", "#E67E22", "#1ABC9C",
    )


def test_state_color_and_glyph():
    assert dg.state_color(CacheState.COMPLETE) == GREEN
    assert dg.state_color(CacheState.PARTIAL) == AMBER
    assert dg.state_color(CacheState.ABORTED) == RED
    assert dg.state_color("complete") == GREEN          # raw value strings work too
    for state in CacheState:
        g = dg.state_glyph(state)
        assert isinstance(g, str) and 0 < len(g) <= 2   # ASCII-safe, never emoji
    assert dg.state_color(None) == GREY                 # None-safe (req. 13)
    assert dg.state_glyph(None) == "?"


def test_tier_status_chain_colors():
    assert dg.tier_color(StorageTier.HOT) == ORANGE      # req. 10 orange-red hot
    assert dg.tier_color("cold") == BLUE
    assert dg.tier_color(StorageTier.OTHER) == GREY
    assert dg.status_color(LinkStatus.SYMLINK) == BLUE   # 1-hop blue (master plan §5.2)
    assert dg.status_color(LinkStatus.CASCADED) == ORANGE
    assert dg.status_color(LinkStatus.BROKEN) == RED
    assert dg.status_color(LinkStatus.LOOP) == RED
    assert dg.chain_color("Real file") == GREY
    assert dg.chain_color("1-hop") == BLUE
    assert dg.chain_color("Cascaded (2-hop)") == ORANGE
    assert dg.chain_color("Cascaded (5-hop)") == ORANGE
    assert dg.chain_color("Broken") == RED and dg.chain_color("Loop") == RED
    assert dg.chain_color(None) == GREY


# --------------------------------------------------------------------------- #
# text helpers (test plan: "format_bytes used in text", sizeHint heights)
# --------------------------------------------------------------------------- #
def test_size_lines_use_format_bytes():
    m = ModelEntry(org="a", name="b", size_logical=3 * 1024**3, size_shared=1024**3)
    assert dg.size_lines(m) == [format_bytes(3 * 1024**3), f"shared {format_bytes(1024**3)}"]
    m.size_shared = 0
    assert dg.size_lines(m) == [format_bytes(3 * 1024**3)]     # no shared line at 0 (req. 11)
    f = FileEntry(rel_path="x", size=512)
    assert dg.size_lines(f) == ["512 B"]
    assert dg.size_lines(None) == []                            # None-safe


def test_quant_chips():
    chips = dg.quant_chips(["Q8_0", "Q4_K_M", "BF16", "FP16"], primary="Q8_0")
    assert chips == [("Q8_0", True), ("Q4_K_M", False), ("BF16", False), ("+1", False)]
    assert dg.quant_chips(["BF16"], "BF16") == [("BF16", True)]   # ≤3 → no overflow chip
    assert dg.quant_chips([], None) == []
    assert dg.quant_chips(None, None) == []                       # None-safe (req. 13)
    dupes = dg.quant_chips(["Q8_0", "Q8_0", "BF16"], None)
    assert [c for c, _ in dupes] == ["Q8_0", "BF16"]              # duplicates dropped


# --------------------------------------------------------------------------- #
# StateBadgeDelegate (req. 9) — one paint per state + selection + safety
# --------------------------------------------------------------------------- #
ALL_STATES = [
    CacheState.COMPLETE, CacheState.PARTIAL,
    CacheState.ABORTED, CacheState.UNKNOWN,
]


@pytest.mark.parametrize("state", ALL_STATES)
def test_badge_paint_every_state(qapp, painted, state):
    model, _repos = painted
    repo = {CacheState.COMPLETE: "acme/complete-hot",
            CacheState.PARTIAL: "acme/partial-cold",
            CacheState.ABORTED: "acme/aborted-other",
            CacheState.UNKNOWN: "badco/unknown-x"}[state]
    idx = col(find_node(model, repo_id=repo), 1)
    img = paint(StateBadgeDelegate(), idx)
    assert painted_pixels(img) > 0, f"nothing painted for {state}"


def test_badge_colours_match_palette(qapp, painted):
    """The pill fill pixel equals the state colour (solid pill, white text)."""
    model, _ = painted
    delegates_ok = True
    for repo, expected in [
        ("acme/complete-hot", GREEN), ("acme/partial-cold", AMBER),
        ("acme/aborted-other", RED), ("badco/unknown-x", GREY),
    ]:
        idx = col(find_node(model, repo_id=repo), 1)
        img = paint(StateBadgeDelegate(), idx)
        want = QColor(expected).name().upper()
        found = any(
            img.pixelColor(x, y).name().upper() == want
            for y in range(20, 40) for x in range(150, 260)
        )
        delegates_ok &= found
    assert delegates_ok


def test_badge_selection_background_first(qapp, painted):
    """Req. 9 — selected rows get the highlight background drawn first."""
    model, _ = painted
    idx = col(find_node(model, repo_id="acme/complete-hot"), 1)
    img = paint(StateBadgeDelegate(), idx, selected=True)
    highlight = QApplication.instance().palette().highlight().color()
    # the pill is centred → the corners show the selection fill, not white
    assert painted_pixels(img) > 0
    corner = img.pixelColor(2, 2)
    assert corner != QColor("white"), "selection background not drawn first"
    # fillRect paints the exact palette colour — allow only ±1 rounding
    assert abs(corner.red() - highlight.red()) <= 1
    assert abs(corner.green() - highlight.green()) <= 1
    assert abs(corner.blue() - highlight.blue()) <= 1


def test_badge_org_row_uses_worst_state(qapp, painted):
    model, _ = painted
    model_idx = find_node(model, repo_id="acme/aborted-other")
    org_idx = model_idx.parent()          # OrgNode "acme" (SP-13 root level above)
    root_idx = org_idx.parent()           # synthesised legacy RootNode
    assert org_idx.isValid() and root_idx.isValid()
    for row_idx in (org_idx, root_idx):
        img = paint(StateBadgeDelegate(), col(row_idx, 1))
        assert painted_pixels(img) > 0
        # acme contains aborted-other → worst-state red must appear somewhere
        want = QColor(RED).name().upper()
        found = any(
            img.pixelColor(x, y).name().upper() == want
            for y in range(10, 50) for x in range(100, 300)
        )
        assert found


def test_badge_needs_no_widget_and_survives_odd_rows(qapp, painted):
    """Req. 13 — QStyleOptionViewItem without widget/colour data never raises."""
    model, _ = painted
    idx = col(find_node(model, repo_id="acme/complete-hot"), 1)
    opt = QStyleOptionViewItem()          # bare option: no font/palette set
    opt.rect = QRect(0, 0, 400, 60)
    img = QImage(400, 60, QImage.Format.Format_RGB32)
    img.fill(QColor("white"))
    painter = QPainter(img)
    try:
        StateBadgeDelegate().paint(painter, opt, idx)   # must not raise
    finally:
        painter.end()
    assert painted_pixels(img) > 0
    # invalid index + other columns → graceful fallback to the base delegate
    for d in (StateBadgeDelegate(), StorageDelegate(), SizeDelegate(), QuantDelegate()):
        paint(d, idx)                                        # col-1 cell: base paints it
        paint(d, _invalid_index())                           # invalid index: no raise


# --------------------------------------------------------------------------- #
# StorageDelegate (req. 10) — tiers, chain labels, SYMLINKED chip
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("repo,tier", [
    ("acme/complete-hot", StorageTier.HOT),
    ("acme/partial-cold", StorageTier.COLD),
    ("acme/aborted-other", StorageTier.OTHER),
    ("badco/unknown-x", StorageTier.UNKNOWN),
])
def test_storage_paint_tiers(qapp, painted, repo, tier):
    model, _ = painted
    idx = col(find_node(model, repo_id=repo), 4)
    img = paint(StorageDelegate(), idx)
    assert painted_pixels(img) > 0, f"nothing painted for tier {tier}"


def test_storage_hot_is_orange_cold_is_blue(qapp, painted):
    model, _ = painted
    hot = paint(StorageDelegate(), col(find_node(model, repo_id="acme/complete-hot"), 4))
    cold = paint(StorageDelegate(), col(find_node(model, repo_id="acme/partial-cold"), 4))
    for img, colour in ((hot, ORANGE), (cold, BLUE)):
        want = QColor(colour).name().upper()
        assert any(
            img.pixelColor(x, y).name().upper() == want
            for y in range(10, 50) for x in range(0, 200)
        )


@pytest.mark.parametrize("rel,status", [
    ("real.dat", LinkStatus.REAL),
    ("one.gguf", LinkStatus.SYMLINK),
    ("casc.gguf", LinkStatus.CASCADED),
    ("broken.gguf", LinkStatus.BROKEN),
    ("loop.gguf", LinkStatus.LOOP),
])
def test_storage_paint_chain_labels(qapp, painted, rel, status):
    model, _ = painted
    fidx = find_node(model, rel_path=rel)
    assert isinstance(model.node_for(fidx), FileNode)
    img = paint(StorageDelegate(), col(fidx, 4))
    assert painted_pixels(img) > 0, f"nothing painted for {status}"
    want = QColor(dg.status_color(status)).name().upper()
    found = any(
        img.pixelColor(x, y).name().upper() == want
        for y in range(15, 45) for x in range(0, 250)
    )
    assert found, f"{status} colour {want} not painted"


def test_storage_symlinked_chip_and_tooltip(qapp, painted):
    """Req. 10 — cyan SYMLINKED chip; tooltip text lives on ToolTipRole."""
    model, _ = painted
    idx = find_node(model, repo_id="extco/moved")
    img = paint(StorageDelegate(), col(idx, 4))
    assert painted_pixels(img) > 0
    want = QColor(CYAN).name().upper()
    assert any(
        img.pixelColor(x, y).name().upper() == want
        for y in range(10, 50) for x in range(40, 399)
    ), "cyan SYMLINKED chip not found"
    tip4 = model.data(col(idx, 4), TOOLTIP) or ""
    tip0 = model.data(col(idx, 0), TOOLTIP) or ""
    assert "/mnt/cold/models--extco--moved" in tip4
    assert "symlink" in tip4.casefold() and "/mnt/cold" in tip0


def test_storage_group_rows_fall_back_gracefully(qapp, painted):
    model, _ = painted
    mn = find_node(model, repo_id="acme/files")
    group = model.index(0, 0, mn)      # snapshot DetailNode row
    assert model.node_for(group) is not None
    img = paint(StorageDelegate(), col(group, 4))   # no tier/chain → base fallback
    assert isinstance(img, QImage)                 # (no raise is the assertion)


# --------------------------------------------------------------------------- #
# SizeDelegate (req. 11)
# --------------------------------------------------------------------------- #
def test_size_paint_and_two_line_hint(qapp, painted):
    model, _ = painted
    hot = find_node(model, repo_id="acme/complete-hot")   # shared > 0 → two lines
    d = SizeDelegate()
    img = paint(d, col(hot, 2))
    assert painted_pixels(img) > 0
    opt = QStyleOptionViewItem()
    opt.rect = QRect(0, 0, 400, 60)
    f = QFont(); f.setPixelSize(12); opt.font = f
    hint = d.sizeHint(opt, col(hot, 2))
    line_h = dg._font_metrics(opt).height()
    assert hint.height() >= 2 * line_h               # req. 11: two lines reserved
    plain = find_node(model, repo_id="acme/partial-cold")   # no shared part
    hint2 = d.sizeHint(opt, col(plain, 2))
    assert hint2.height() == hint.height()           # stable row height either way


def test_size_file_row_single_line(qapp, painted):
    model, _ = painted
    fidx = find_node(model, rel_path="one.gguf")
    img = paint(SizeDelegate(), col(fidx, 2))        # FileEntry → one line, no raise
    assert painted_pixels(img) > 0
    d = SizeDelegate()
    opt = QStyleOptionViewItem(); opt.rect = QRect(0, 0, 400, 60)
    hint = d.sizeHint(opt, col(fidx, 2))
    assert hint.height() > 0 and hint.width() > 0


def test_size_org_row_and_none_safe(qapp, painted):
    model, _ = painted
    org = model.index(0, 0, QModelIndex())          # org: no ModelEntry → base fallback
    img = paint(SizeDelegate(), col(org, 2))
    assert isinstance(img, QImage)
    assert dg.size_lines(model.node_for(org)) == []  # helper treats groups as empty


# --------------------------------------------------------------------------- #
# QuantDelegate (req. 12)
# --------------------------------------------------------------------------- #
def test_quant_chips_painted_with_overflow(qapp, painted):
    model, _ = painted
    idx = col(find_node(model, repo_id="acme/complete-hot"), 3)   # 4 quants → +N chip
    img = paint(QuantDelegate(), idx)
    assert painted_pixels(img) > 0
    blue = QColor(BLUE).name().upper()               # primary chip outline is BLUE
    assert any(
        img.pixelColor(x, y).name().upper() == blue
        for y in range(15, 45) for x in range(0, 399)
    )


def test_quant_file_row_and_empty(qapp, painted):
    model, _ = painted
    fidx = find_node(model, rel_path="one.gguf")     # FileEntry without quant label
    img = paint(QuantDelegate(), col(fidx, 3))       # → base fallback, no raise
    assert isinstance(img, QImage)
    plain = find_node(model, repo_id="acme/partial-cold")
    img2 = paint(QuantDelegate(), col(plain, 3))     # single BF16 chip, bold primary
    assert painted_pixels(img2) > 0


# --------------------------------------------------------------------------- #
# SP-13 — root rows & folder-layout models
# --------------------------------------------------------------------------- #
@pytest.fixture
def multi_root_model(qapp):
    """5 roots (HF, Unsloth RO, LM Studio, external HF, empty models folder)."""
    roots = [
        ModelRoot(id="r-hf", kind=RootKind.HF_CACHE, path=Path("/hub"),
                  layout=LayoutKind.HF_HUB, model_count=1,
                  total_unique_bytes=3 * 1024**3, total_logical_bytes=3 * 1024**3),
        ModelRoot(id="r-un", kind=RootKind.UNSLOTH, path=Path("/unsloth"),
                  layout=LayoutKind.FLAT, model_count=1,
                  total_unique_bytes=2 * 1024**2, total_logical_bytes=2 * 1024**2,
                  read_only=True),
        ModelRoot(id="r-lm", kind=RootKind.LMSTUDIO, path=Path("/lm"),
                  layout=LayoutKind.PUBLISHER_MODEL, model_count=1,
                  total_unique_bytes=1024**2, total_logical_bytes=1024**2),
        ModelRoot(id="r-ext", kind=RootKind.HF_CACHE_EXTERNAL, path=Path("/ext"),
                  layout=LayoutKind.HF_HUB, model_count=1,
                  total_unique_bytes=512, total_logical_bytes=512),
        ModelRoot(id="r-empty", kind=RootKind.MODELS_FOLDER, path=Path("/models"),
                  layout=LayoutKind.FLAT, model_count=0),
    ]
    hf = ModelEntry(org="acme", name="hf-model", state=CacheState.COMPLETE,
                    storage_tier=StorageTier.HOT, size_logical=3 * 1024**3,
                    quantizations=["Q8_0", "Q4_K_M", "BF16", "FP16"],
                    primary_quant="Q8_0", root_id="r-hf", layout=LayoutKind.HF_HUB)
    un = ModelEntry(org="", name="flat-model", repo_id="flat-model",
                    state=CacheState.PARTIAL, storage_tier=StorageTier.COLD,
                    size_logical=2 * 1024**2, quantizations=["Q4_K_M"],
                    root_id="r-un", layout=LayoutKind.FLAT)
    lm = ModelEntry(org="lmstudio-community", name="lm-model",
                    state=CacheState.COMPLETE, storage_tier=StorageTier.OTHER,
                    size_logical=1024**2, quantizations=["Q8_0"],
                    external_symlink=True, real_path=Path("/mnt/cold/lm-model"),
                    root_id="r-lm", layout=LayoutKind.PUBLISHER_MODEL)
    lm.files = [_chain_file("w.gguf", LinkStatus.CASCADED, hops=2)]
    ext = ModelEntry(org="acme", name="ext-model", state=CacheState.ABORTED,
                     storage_tier=StorageTier.UNKNOWN, size_logical=512,
                     root_id="r-ext", layout=LayoutKind.HF_HUB)
    model = CacheTreeModel()
    model.set_scan(CacheScan(models=[hf, un, lm, ext], roots=roots))
    return model


def test_palette_sp13_constants():
    assert dg.PURPLE == "#9B59B6"
    assert dg.KIND_COLORS[RootKind.HF_CACHE] == BLUE
    assert dg.KIND_COLORS[RootKind.HF_CACHE_EXTERNAL] == CYAN
    assert dg.KIND_COLORS[RootKind.UNSLOTH] == ORANGE
    assert dg.KIND_COLORS[RootKind.LMSTUDIO] == PURPLE
    assert dg.KIND_COLORS[RootKind.MODELS_FOLDER] == "#7F8C8D"
    assert dg.KIND_COLORS["lmstudio"] == PURPLE          # value-string lookups too
    assert dg.KIND_LABELS["hf_cache"] == "HF"
    assert dg.KIND_LABELS["hf_cache_external"] == "HF ext"
    assert dg.KIND_LABELS["unsloth"] == "Unsloth"
    assert dg.KIND_LABELS["lmstudio"] == "LM Studio"
    assert dg.KIND_LABELS["models_folder"] == "Models"
    assert dg.kind_color(RootKind.LMSTUDIO) == PURPLE
    assert dg.kind_color("unsloth") == ORANGE
    assert dg.kind_color(None) == GREY
    assert dg.kind_label(RootKind.HF_CACHE) == "HF"
    assert dg.kind_label("weird-kind") == "weird-kind"


@pytest.mark.parametrize("root_id", ["r-hf", "r-un", "r-lm", "r-ext", "r-empty"])
def test_root_paint_smoke_all_kinds(qapp, multi_root_model, root_id):
    idx = multi_root_model.index_for_root(root_id)
    assert idx.isValid()
    for delegate, colno in ((StateBadgeDelegate(), 1), (SizeDelegate(), 2),
                            (QuantDelegate(), 3), (StorageDelegate(), 4)):
        img = paint(delegate, col(idx, colno))
        assert isinstance(img, QImage)
    assert painted_pixels(paint(StateBadgeDelegate(), col(idx, 1))) > 0
    assert painted_pixels(paint(QuantDelegate(), col(idx, 3))) > 0
    assert painted_pixels(paint(StorageDelegate(), col(idx, 4))) > 0


def test_root_badge_worst_state_and_empty_dash(qapp, multi_root_model):
    lm = multi_root_model.index_for_root("r-lm")     # all COMPLETE
    img = paint(StateBadgeDelegate(), col(lm, 1))
    want = QColor(GREEN).name().upper()
    assert any(img.pixelColor(x, y).name().upper() == want
               for y in range(10, 50) for x in range(100, 300))
    un = multi_root_model.index_for_root("r-un")     # PARTIAL child → amber
    img = paint(StateBadgeDelegate(), col(un, 1))
    want = QColor(AMBER).name().upper()
    assert any(img.pixelColor(x, y).name().upper() == want
               for y in range(10, 50) for x in range(100, 300))
    ext = multi_root_model.index_for_root("r-ext")   # ABORTED child → red
    img = paint(StateBadgeDelegate(), col(ext, 1))
    want = QColor(RED).name().upper()
    assert any(img.pixelColor(x, y).name().upper() == want
               for y in range(10, 50) for x in range(100, 300))
    # empty root → muted em-dash: something painted, no state-coloured pill
    empty = multi_root_model.index_for_root("r-empty")
    img = paint(StateBadgeDelegate(), col(empty, 1))
    assert painted_pixels(img) > 0
    cols = {img.pixelColor(x, y).name().upper()
            for y in range(0, 60, 2) for x in range(0, 400, 2)}
    for state_col in (GREEN, AMBER, RED, BLUE):
        assert QColor(state_col).name().upper() not in cols


def test_root_size_delegate_two_lines(qapp, multi_root_model):
    lm = multi_root_model.index_for_root("r-lm")
    d = SizeDelegate()
    img = paint(d, col(lm, 2))
    assert painted_pixels(img) > 0
    opt = QStyleOptionViewItem()
    opt.rect = QRect(0, 0, 400, 60)
    f = QFont()
    f.setPixelSize(12)
    opt.font = f
    hint = d.sizeHint(opt, col(lm, 2))
    assert hint.height() >= 2 * dg._font_metrics(opt).height()
    lines = dg.root_size_lines(multi_root_model.node_for(lm))
    assert lines == [format_bytes(1024**2), "1 model(s)"]
    assert dg.root_size_lines(None) == []
    # empty root: helper returns no lines → base paint (no raise)
    empty = multi_root_model.index_for_root("r-empty")
    assert dg.root_size_lines(multi_root_model.node_for(empty)) == []
    assert isinstance(paint(d, col(empty, 2)), QImage)


def test_root_quant_chips_and_empty_dash(qapp, multi_root_model):
    hf = multi_root_model.index_for_root("r-hf")     # 4 quants → 3 chips + "+1"
    img = paint(QuantDelegate(), col(hf, 3))
    assert painted_pixels(img) > 0
    grey = QColor(GREY).name().upper()               # outlined chips are grey
    assert any(img.pixelColor(x, y).name().upper() == grey
               for y in range(15, 45) for x in range(0, 399))
    empty = multi_root_model.index_for_root("r-empty")
    img2 = paint(QuantDelegate(), col(empty, 3))
    assert painted_pixels(img2) > 0                  # muted em-dash
    assert QuantDelegate._root_chips("Q8_0, BF16, +2") == [
        ("Q8_0", False), ("BF16", False), ("+2", False)]
    assert QuantDelegate._root_chips("Q8_0") == [("Q8_0", False)]
    assert QuantDelegate._root_chips("") == []
    assert QuantDelegate._root_chips(None) == []


def test_root_storage_kind_chips_ro_and_layout(qapp, multi_root_model):
    def img_for(root_id):
        return paint(StorageDelegate(),
                     col(multi_root_model.index_for_root(root_id), 4))

    for root_id, colour in (("r-hf", BLUE), ("r-lm", PURPLE),
                            ("r-ext", CYAN), ("r-empty", GREY)):
        img = img_for(root_id)
        assert painted_pixels(img) > 0
        want = QColor(colour).name().upper()
        assert any(img.pixelColor(x, y).name().upper() == want
                   for y in range(10, 50) for x in range(0, 399)), root_id
    # read-only Unsloth root: orange kind chip + cyan RO chip
    img = img_for("r-un")
    for colour in (ORANGE, CYAN):
        want = QColor(colour).name().upper()
        assert any(img.pixelColor(x, y).name().upper() == want
                   for y in range(10, 50) for x in range(0, 399)), colour


def test_folder_model_storage_chain_summary_and_symlinked(qapp, multi_root_model):
    lm_model = multi_root_model.index_for_key(("r-lm", "lmstudio-community/lm-model"))
    assert lm_model.isValid()
    img = paint(StorageDelegate(), col(lm_model, 4))
    assert painted_pixels(img) > 0
    # tier OTHER pill (grey), cascaded chain marker (orange), SYMLINKED chip (cyan)
    for colour in (GREY, ORANGE, CYAN):
        want = QColor(colour).name().upper()
        assert any(img.pixelColor(x, y).name().upper() == want
                   for y in range(10, 50) for x in range(0, 399)), colour
    # HF model unchanged: tier pill only (HOT orange), no chain marker
    hf_model = multi_root_model.index_for_key(("r-hf", "acme/hf-model"))
    img2 = paint(StorageDelegate(), col(hf_model, 4))
    want = QColor(ORANGE).name().upper()
    assert any(img2.pixelColor(x, y).name().upper() == want
               for y in range(10, 50) for x in range(0, 200))


def test_root_delegates_noop_on_invalid_and_detail_rows(qapp, multi_root_model):
    invalid = QModelIndex()
    lm_model = multi_root_model.index_for_key(("r-lm", "lmstudio-community/lm-model"))
    files_group = multi_root_model.index(0, 0, lm_model)
    assert multi_root_model.node_for(files_group) is not None
    for d in (StateBadgeDelegate(), StorageDelegate(), SizeDelegate(), QuantDelegate()):
        paint(d, invalid)
        for c in range(6):
            assert isinstance(paint(d, col(files_group, c)), QImage)
