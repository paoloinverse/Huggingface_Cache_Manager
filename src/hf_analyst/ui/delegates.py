"""Item delegates & palette constants for the cache tree (SP-05 reqs. 8–13).

Everything critical is **drawn** with ``QPainter`` (pills, chips, swatches) so
the look never depends on installed emoji fonts — headless boxes would render
tofu otherwise (subplan risk note).  Every delegate is None-data-safe and works
without a widget (offscreen tests).

Column mapping (see :mod:`hf_analyst.ui.tree_model` for the data contract):

- :class:`StateBadgeDelegate` — column 1: rounded state pill (white text, 14 px);
  org/root rows show the worst descendant state; empty root/org → muted dash.
- :class:`StorageDelegate`    — column 4: tier pill + hop label / SYMLINKED chip;
  root rows paint the kind chip (+ ``RO`` / layout chips); folder-layout models
  add the chain summary (SP-13).
- :class:`SizeDelegate`       — column 2: size line + muted ``shared …`` second line;
  root rows: ``total_unique_bytes`` + muted ``N model(s)``.
- :class:`QuantDelegate`      — column 3: up to 3 quant chips + ``+N``, primary bold;
  root rows parse the DisplayRole summary, empty → muted dash.

The ``SYMLINKED`` chip's tooltip (req. 10) is served by the model's
``ToolTipRole`` — ``QStyleOptionViewItem`` has no toolTip field to set from a
delegate, so the text lives on the row data instead (see ``tree_model``).
"""
from __future__ import annotations

import logging

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem

from ..models import CacheState, FileEntry, LayoutKind, LinkStatus, ModelEntry, RootKind, StorageTier
from ..scanner import format_bytes
from .tree_model import (
    DetailNode,
    FileNode,
    ModelNode,
    Node,
    OrgNode,
    RootNode,
    chain_summary,
    state_label,
    state_severity,
)

logger = logging.getLogger(__name__)

__all__ = [
    "GREEN", "AMBER", "RED", "BLUE", "ORANGE", "CYAN", "GREY", "PURPLE",
    "KIND_COLORS", "KIND_LABELS", "kind_color", "kind_label",
    "state_color", "state_glyph", "tier_color", "status_color", "chain_color",
    "size_lines", "quant_chips",
    "StateBadgeDelegate", "StorageDelegate", "SizeDelegate", "QuantDelegate",
]

# --------------------------------------------------------------------------- #
# Palette constants (req. 8 — exact values from the subplan)
# --------------------------------------------------------------------------- #
GREEN = "#2ECC71"   # complete / healthy
AMBER = "#F39C12"   # partial / .incomplete present
RED = "#E74C3C"     # aborted / broken / loop / denied
BLUE = "#3498DB"    # 1-hop links, cold storage accent
ORANGE = "#E67E22"  # cascaded (2+ hop) links, hot storage accent
CYAN = "#1ABC9C"    # external symlink / drive chip
GREY = "#7F8C8D"    # neutral: OTHER tier, real files, unknown state (extra constant)
PURPLE = "#9B59B6"  # LM Studio root kind (SP-13 req. 9)


class _KindDict(dict):
    """dict whose lookups accept ``RootKind`` members and value strings alike
    (str-Enum members hash by name, not value — SP-05 note)."""

    @staticmethod
    def _norm(key):
        v = getattr(key, "value", key)
        return str(v).lower() if isinstance(v, str) else v

    def __missing__(self, key):
        norm = self._norm(key)
        for k, v in self.items():
            if self._norm(k) == norm:
                return v
        raise KeyError(key)

    def __contains__(self, key) -> bool:
        try:
            self[key]
            return True
        except KeyError:
            return False

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default


KIND_COLORS = _KindDict({
    RootKind.HF_CACHE: BLUE,
    RootKind.HF_CACHE_EXTERNAL: CYAN,
    RootKind.UNSLOTH: ORANGE,
    RootKind.LMSTUDIO: PURPLE,
    RootKind.MODELS_FOLDER: "#7F8C8D",
})
KIND_LABELS = _KindDict({
    "hf_cache": "HF",
    "hf_cache_external": "HF ext",
    "unsloth": "Unsloth",
    "lmstudio": "LM Studio",
    "models_folder": "Models",
})


def kind_color(kind) -> str:
    """Hex colour for a :class:`RootKind` (unknown/None degrade to ``GREY``)."""
    return KIND_COLORS.get(kind, GREY)


def kind_label(kind) -> str:
    """Short chip label for a :class:`RootKind` (``HF``, ``LM Studio``, …)."""
    got = KIND_LABELS.get(kind)
    if got:
        return got
    raw = _enum_value(kind)
    return str(raw) if raw else "?"

# Keyed by enum *value* strings so raw text works too.
_STATE_COLORS = {"complete": GREEN, "partial": AMBER, "aborted": RED, "unknown": GREY}
_TIER_COLORS = {
    "hot": ORANGE,        # req. 10 — orange-red
    "cold": BLUE,
    "other": GREY,
    "unknown": GREY,
}
_STATUS_COLORS = {     # LinkStatus → swatch/label colour (req. 10)
    "real": GREY,
    "symlink": BLUE,
    "cascaded": ORANGE,
    "broken": RED,
    "loop": RED,
    "denied": RED,
}
# ASCII-safe glyphs (no emoji fonts needed; req. 8/risk note)
_STATE_GLYPHS = {"complete": "+", "partial": "!", "aborted": "x", "unknown": "?"}


def _enum_value(x) -> str | None:
    if x is None:
        return None
    v = getattr(x, "value", x)
    return str(v).lower() if isinstance(v, str) else str(v)


def state_color(state: CacheState | str | None) -> str:
    """Hex colour for a state; unknown/None inputs degrade to ``GREY``."""
    return _STATE_COLORS.get(_enum_value(state), GREY)


def state_glyph(state: CacheState | str | None) -> str:
    """Single ASCII-safe glyph for a state (``+ ! x ?``) — tooltips/accessibility only;
    the badge delegate paints shapes, not glyphs."""
    return _STATE_GLYPHS.get(_enum_value(state), "?")


def tier_color(tier: StorageTier | str | None) -> str:
    return _TIER_COLORS.get(_enum_value(tier), GREY)


def status_color(status: LinkStatus | str | None) -> str:
    """Colour for a :class:`~hf_analyst.models.LinkStatus` (tree-model swatches)."""
    return _STATUS_COLORS.get(_enum_value(status), GREY)


def chain_color(label: str | None) -> str:
    """Req. 10 — hop-label colour from :attr:`SymlinkChain.label` text."""
    if not label:
        return GREY
    low = str(label).lower()
    if "cascaded" in low:
        return ORANGE
    if "broken" in low or "loop" in low or "denied" in low:
        return RED
    if "1-hop" in low:
        return BLUE
    if "real" in low:
        return GREY
    return GREY


# --------------------------------------------------------------------------- #
# Testable text helpers (also used by paint)
# --------------------------------------------------------------------------- #
def size_lines(entry: ModelEntry | FileEntry | None) -> list[str]:
    """Req. 11 — ``["<size>"]`` or ``["<size>", "shared <size>"]``.

    Models get the two-line treatment (second line only when shared > 0);
    file rows get their single logical size; anything else → ``[]``.
    """
    if isinstance(entry, ModelEntry):
        lines = [format_bytes(entry.size_logical)]
        if entry.size_shared > 0:
            lines.append(f"shared {format_bytes(entry.size_shared)}")
        return lines
    if isinstance(entry, FileEntry):
        return [format_bytes(entry.size)]
    return []


def quant_chips(
    quantizations,
    primary: str | None = None,
) -> list[tuple[str, bool]]:
    """Req. 12 — up to three ``(label, is_primary)`` chips plus a ``("+N", False)``
    overflow chip when more quants exist.  Duplicates are dropped first."""
    labels: list[str] = []
    for q in quantizations or ():
        s = str(q).strip()
        if s and s not in labels:
            labels.append(s)
    if not labels:
        return []
    out: list[tuple[str, bool]] = [
        (lab, primary is not None and lab == primary) for lab in labels[:3]
    ]
    if len(labels) > 3:
        out.append((f"+{len(labels) - 3}", False))
    return out


# --------------------------------------------------------------------------- #
# Delegate base helpers
# --------------------------------------------------------------------------- #
def _node_of(index) -> Node | None:
    """The tree-model node behind ``index`` via UserRole (req. 2), or None.

    Never raises: invalid indexes and rows without a node both give ``None``
    (req. 13 no-op safety).
    """
    try:
        if index is None or not index.isValid():
            return None
        value = index.data(Qt.ItemDataRole.UserRole)
    except Exception:  # pragma: no cover - defensive against exotic models
        return None
    return value if isinstance(value, Node) else None


def _entry_of(index):
    """The ``ModelEntry`` for model rows, the ``FileEntry`` for file rows, else ``None``."""
    node = _node_of(index)
    if isinstance(node, ModelNode):
        return node.model
    if isinstance(node, FileNode):
        return node.entry
    return None


def _descendant_models(node: Node) -> list[ModelEntry]:
    """Model entries beneath an org/root node (depth-first, tree order)."""
    out: list[ModelEntry] = []
    for c in getattr(node, "children", ()) or ():
        if isinstance(c, ModelNode):
            out.append(c.model)
        elif isinstance(c, (OrgNode, RootNode)):
            out.extend(_descendant_models(c))
    return out


def root_size_lines(node: RootNode | None) -> list[str]:
    """SP-13 req. 11 — ``[format_bytes(total_unique_bytes), "N model(s)"]``."""
    if not isinstance(node, RootNode):
        return []
    models = _descendant_models(node)
    if not models:
        return []
    total = int(getattr(node.root, "total_unique_bytes", 0) or 0)
    return [format_bytes(total), f"{len(models)} model(s)"]


def _resolve_state(index) -> CacheState | str | None:
    """Row state: model's own; org/root's worst child; else parsed display text; else None."""
    node = _node_of(index)
    if isinstance(node, ModelNode):
        return node.model.state
    if isinstance(node, (OrgNode, RootNode)):
        models = _descendant_models(node)
        if not models:
            return None
        return max(models, key=lambda m: state_severity(m.state)).state
    text = index.data(Qt.ItemDataRole.DisplayRole)
    if text:
        low = str(text).strip().casefold()
        for value in ("complete", "partial", "aborted", "unknown"):
            if low == value or low == state_label(value).casefold():
                return value
    return None


class _ChipMixin:
    """Shared painting primitives — all QPainter-drawn, widget-free safe."""

    def _prepare(self, option: QStyleOptionViewItem, index):
        """Copy + normalise the style option; returns it ready for painting."""
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        return opt

    @staticmethod
    def _fill_selection(painter: QPainter, opt: QStyleOptionViewItem) -> None:
        """Req. 9 — draw the selection background first when selected."""
        if opt.state & QStyle.State.State_Selected:
            painter.fillRect(opt.rect, opt.palette.highlight())

    @staticmethod
    def _pill(
        painter: QPainter,
        rect: QRect,
        text: str,
        colour: str,
        *,
        font: QFont | None = None,
        text_colour: str = "#FFFFFF",
        outline: bool = False,
    ) -> int:
        """Draw one capsule/pill and return its width.  ``outline`` chips get a
        coloured border on transparent fill instead of a solid fill."""
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if font is not None:
            painter.setFont(font)
        fm = painter.fontMetrics()
        width = min(rect.width(), fm.horizontalAdvance(text) + 16)
        pill = QRect(rect.left(), rect.top() + (rect.height() - _pill_height(fm)) // 2,
                     width, _pill_height(fm))
        radius = max(3.0, pill.height() / 2.0)
        if outline:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(colour), 1))
        else:
            painter.setBrush(QColor(colour))
            painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(pill, radius, radius)
        if not outline:  # solid pill → white text for contrast (req. 9)
            painter.setPen(QColor(text_colour))
            painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, text)
        else:
            painter.setPen(QColor(colour))
            painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()
        return width

    @staticmethod
    def _dot(painter: QPainter, x: int, cy: int, colour: str) -> None:
        """Small chain glyph: a coloured dot (no emoji fonts needed)."""
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(colour))
        painter.drawEllipse(x, cy - 4, 8, 8)
        painter.restore()

    def _hint(self, option: QStyleOptionViewItem | None, index, *, width: int,
              lines: int = 1) -> QSize:
        """Non-zero size hint with sane offscreen minimums (req. 11/13)."""
        fm = _font_metrics(option)
        height = max(20, fm.height() * lines + 6)
        return QSize(max(width, fm.horizontalAdvance("WWWW") + 12), height)


def _pill_height(fm) -> int:
    return max(16, min(24, fm.height() + 6))


def _font_metrics(option) -> QFontMetrics:
    """Font metrics from a style option, or a safe fixed-px default offscreen."""
    try:
        if option is not None:
            fm = QFontMetrics(option.font)
            if fm.height() > 0:
                return fm
    except Exception:  # pragma: no cover - defensive
        pass
    f = QFont()
    f.setPixelSize(12)
    return QFontMetrics(f)


# --------------------------------------------------------------------------- #
# State badge (column 1, req. 9)
# --------------------------------------------------------------------------- #
class StateBadgeDelegate(QStyledItemDelegate, _ChipMixin):
    """Rounded state pill in the row's state colour with white text.

    ``Complete``/``Partial``/``Aborted``/``Unknown`` at a 14 px font; honours
    ``option.rect`` and paints the selection background first.  Org/root rows
    paint their worst-descendant state pill; a root/org with no models gets a
    muted ``—`` (no pill, SP-13 req. 10).  Rows without a resolvable state get
    a grey ``?`` pill (req. 13 — never raises).
    """

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        if index.column() != 1:
            super().paint(painter, option, index)
            return
        node = _node_of(index)
        if isinstance(node, (DetailNode, FileNode)):
            super().paint(painter, option, index)
            return
        opt = self._prepare(option, index)
        if isinstance(node, (OrgNode, RootNode)) and not _descendant_models(node):
            # no models → muted em-dash, no pill (SP-13 req. 10); drawn as a
            # geometric line so it never depends on installed fonts
            painter.save()
            painter.setClipRect(opt.rect)
            self._fill_selection(painter, opt)
            cx = opt.rect.left() + opt.rect.width() // 2
            cy = opt.rect.top() + opt.rect.height() // 2
            painter.fillRect(QRect(cx - 7, cy - 2, 14, 4), QColor(GREY))
            painter.restore()
            return
        state = _resolve_state(index)
        colour = state_color(state)
        label = state_label(state) if state is not None else (
            str(index.data(Qt.ItemDataRole.DisplayRole))
            if index.data(Qt.ItemDataRole.DisplayRole) else "?"
        )
        font = QFont(opt.font)
        font.setPixelSize(14)  # req. 9 — fixed so the look is font-independent
        painter.save()
        painter.setClipRect(opt.rect)
        self._fill_selection(painter, opt)
        fm = QFontMetrics(font)
        width = min(opt.rect.width() - 4, fm.horizontalAdvance(label) + 20)
        height = min(opt.rect.height() - 4, max(18, fm.height() + 6))
        rect = QRect(
            opt.rect.left() + (opt.rect.width() - width) // 2,
            opt.rect.top() + (opt.rect.height() - height) // 2,
            width, height,
        )
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(colour))
        painter.drawRoundedRect(rect, max(3.0, height / 2.5), max(3.0, height / 2.5))
        painter.setFont(font)
        painter.setPen(QColor("#FFFFFF"))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)
        painter.restore()

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:
        state = _resolve_state(index)
        label = state_label(state) if state is not None else "Complete"
        fm = _font_metrics(option)
        width = max(64, fm.horizontalAdvance(label) + 24)
        return self._hint(option, index, width=width, lines=1)


# --------------------------------------------------------------------------- #
# Storage & symlinks (column 4, req. 10)
# --------------------------------------------------------------------------- #
class StorageDelegate(QStyledItemDelegate, _ChipMixin):
    """Tier pill (``HOT`` orange / ``COLD`` blue / ``OTHER`` grey) plus a cyan
    ``SYMLINKED`` chip for externally-symlinked models; file rows instead get a
    coloured dot + the :attr:`SymlinkChain.label` hop text in the status colour
    (1-hop blue, cascaded orange, broken/loop/denied red, real grey).

    SP-13: root rows paint the kind chip (``KIND_COLORS``), a cyan ``RO`` chip
    when read-only and a small grey layout chip (``HF hub`` / ``models``) when
    there is room; folder-layout models paint tier pill + chain summary +
    ``SYMLINKED``; HF models are unchanged.
    """

    def _chain_marker(self, painter: QPainter, opt: QStyleOptionViewItem, x: int,
                      label: str, colour: str, font: QFont) -> int:
        """Dot + coloured label; returns the next x position."""
        cy = opt.rect.top() + opt.rect.height() // 2
        self._dot(painter, x, cy, colour)
        fm = QFontMetrics(font)
        avail = max(0, opt.rect.right() - x - 12)
        tw = min(fm.horizontalAdvance(label), avail)
        painter.save()
        painter.setPen(QColor(colour))
        painter.setFont(font)
        text_rect = QRect(x + 12, opt.rect.top(), avail, opt.rect.height())
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label)
        painter.restore()
        return x + 12 + tw + 6

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        if index.column() != 4:
            super().paint(painter, option, index)
            return
        node = _node_of(index)
        if not isinstance(node, (RootNode, ModelNode, FileNode)):
            super().paint(painter, option, index)
            return
        opt = self._prepare(option, index)
        painter.save()
        painter.setClipRect(opt.rect)
        self._fill_selection(painter, opt)
        plain = QFont(opt.font)
        bold = QFont(plain)
        bold.setBold(True)
        x = opt.rect.left() + 4
        cy = opt.rect.top() + opt.rect.height() // 2
        if isinstance(node, RootNode):
            r = node.root
            rect = QRect(x, opt.rect.top(), max(1, opt.rect.right() - x), opt.rect.height())
            w = self._pill(painter, rect, kind_label(r.kind), kind_color(r.kind), font=bold)
            x += w + 6
            if getattr(r, "read_only", False):
                rect = QRect(x, opt.rect.top(), max(1, opt.rect.right() - x), opt.rect.height())
                w = self._pill(painter, rect, "RO", CYAN, font=bold)
                x += w + 6
            layout_txt = "HF hub" if str(_enum_value(getattr(r, "layout", None)) or "") == LayoutKind.HF_HUB.value else "models"
            fm = QFontMetrics(plain)
            if x + fm.horizontalAdvance(layout_txt) + 18 <= opt.rect.right():
                rect = QRect(x, opt.rect.top(), max(1, opt.rect.right() - x), opt.rect.height())
                self._pill(painter, rect, layout_txt, GREY, font=plain, outline=True)
        elif isinstance(node, ModelNode):
            m = node.model
            tier_label = (_enum_value(m.storage_tier) or "unknown").upper()
            # NB: _pill caps its width at rect.width() → keep the cap positive.
            rect = QRect(x, opt.rect.top(), max(1, opt.rect.right() - x), opt.rect.height())
            w = self._pill(painter, rect, tier_label, tier_color(m.storage_tier), font=bold)
            x += w + 6
            if str(_enum_value(getattr(m, "layout", LayoutKind.HF_HUB)) or "") != LayoutKind.HF_HUB.value:
                summary = chain_summary([m])
                if summary and x + 24 < opt.rect.right():
                    x = self._chain_marker(painter, opt, x, summary, chain_color(summary), plain)
            if m.external_symlink:  # cyan chip; tooltip text lives on ToolTipRole (module doc)
                rect = QRect(x, opt.rect.top(), max(1, opt.rect.right() - x), opt.rect.height())
                self._pill(painter, rect, "SYMLINKED", CYAN, font=bold)
        else:  # FileNode — chain dot + hop label
            entry = node.entry
            chain = entry.chain
            label = chain.label if chain is not None else (entry.rel_path or "?")
            colour = status_color(chain.status) if chain is not None else GREY
            self._dot(painter, x, cy, colour)
            painter.save()
            painter.setPen(QColor(colour))
            painter.setFont(plain)
            text_rect = QRect(
                x + 12, opt.rect.top(),
                max(0, opt.rect.right() - x - 12), opt.rect.height(),
            )
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label)
            painter.restore()
        painter.restore()

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:
        return self._hint(option, index, width=190, lines=1)


# --------------------------------------------------------------------------- #
# Size (column 2, req. 11)
# --------------------------------------------------------------------------- #
class SizeDelegate(QStyledItemDelegate, _ChipMixin):
    """Two-line size cell: ``format_bytes`` line + muted ``shared …`` line when > 0.

    ``sizeHint`` always reserves **two** lines so rows keep a stable height even
    without a shared part (req. 11).  Root rows (SP-13 req. 11): line 1 is
    ``format_bytes(total_unique_bytes)``, line 2 is a muted ``N model(s)``.
    """

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        if index.column() != 2:
            super().paint(painter, option, index)
            return
        node = _node_of(index)
        if isinstance(node, RootNode):
            lines = root_size_lines(node)
        else:
            entry = _entry_of(index)
            lines = size_lines(entry)
        if not lines:
            super().paint(painter, option, index)
            return
        opt = self._prepare(option, index)
        painter.save()
        painter.setClipRect(opt.rect)
        self._fill_selection(painter, opt)
        fm = _font_metrics(opt)
        lh = fm.height()
        total_h = lh * len(lines)
        y = opt.rect.top() + max(0, (opt.rect.height() - total_h) // 2)
        for i, text in enumerate(lines):
            painter.setPen(QColor(GREY) if i > 0 else self._text_colour(opt))
            band = QRect(
                opt.rect.left() + 4, y + i * lh,
                max(0, opt.rect.width() - 8), lh,
            )
            painter.drawText(band, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
        painter.restore()

    @staticmethod
    def _text_colour(opt: QStyleOptionViewItem) -> QColor:
        try:
            if opt.state & QStyle.State.State_Selected:
                return opt.palette.highlightedText().color()
            return opt.palette.text().color()
        except Exception:  # pragma: no cover - palette always present after init
            return QColor("#000000")

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:
        node = _node_of(index)
        if isinstance(node, RootNode):
            lines = root_size_lines(node) or ["888.8 TiB", "888 model(s)"]
        else:
            entry = _entry_of(index)
            lines = size_lines(entry) or ["888.8 TiB", "shared 888.8 TiB"]
        fm = _font_metrics(option)
        widest = max(fm.horizontalAdvance(t) for t in lines)
        return self._hint(option, index, width=widest + 10, lines=2)  # req. 11: two lines


# --------------------------------------------------------------------------- #
# Quantizations (column 3, req. 12)
# --------------------------------------------------------------------------- #
class QuantDelegate(QStyledItemDelegate, _ChipMixin):
    """Outlined quant chips — up to three plus a ``+N`` overflow chip; the
    primary quantisation is drawn **bold**.

    Root rows (SP-13 req. 12) parse the ``DisplayRole`` summary (e.g.
    ``"Q8_0, BF16, +2"``) into chips; no quants → muted ``—``.
    """

    @staticmethod
    def _root_chips(text) -> list[tuple[str, bool]]:
        if not text:
            return []
        tokens = [t.strip() for t in str(text).split(",") if t.strip()]
        if not tokens:
            return []
        overflow = None
        if tokens and tokens[-1].startswith("+") and tokens[-1][1:].isdigit():
            overflow = tokens.pop()
        chips = [(t, False) for t in tokens[:3]]
        if len(tokens) > 3:
            chips.append((f"+{len(tokens) - 3}", False))
        elif overflow:
            chips.append((overflow, False))
        return chips

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        if index.column() != 3:
            super().paint(painter, option, index)
            return
        node = _node_of(index)
        entry = _entry_of(index)
        if isinstance(node, RootNode):
            text = index.data(Qt.ItemDataRole.DisplayRole)
            chips = self._root_chips(text)
            if not chips:  # empty root → muted em-dash (SP-13 req. 12)
                opt = self._prepare(option, index)
                painter.save()
                painter.setClipRect(opt.rect)
                self._fill_selection(painter, opt)
                cx = opt.rect.left() + opt.rect.width() // 2
                cy = opt.rect.top() + opt.rect.height() // 2
                painter.fillRect(QRect(cx - 7, cy - 2, 14, 4), QColor(GREY))
                painter.restore()
                return
        elif isinstance(node, ModelNode):
            chips = quant_chips(node.model.quantizations, node.model.primary_quant)
        elif isinstance(entry, FileEntry) and entry.quant:
            chips = [(str(entry.quant), True)]
        else:
            text = index.data(Qt.ItemDataRole.DisplayRole)
            chips = (
                quant_chips(str(text).split(",")) if text else []
            )
        if not chips:
            super().paint(painter, option, index)
            return
        opt = self._prepare(option, index)
        painter.save()
        painter.setClipRect(opt.rect)
        self._fill_selection(painter, opt)
        bold = QFont(opt.font)
        bold.setBold(True)
        x = opt.rect.left() + 4
        for label, is_primary in chips:
            colour = BLUE if is_primary else GREY
            rect = QRect(x, opt.rect.top(), opt.rect.right() - x, opt.rect.height())
            w = self._pill(
                painter, rect, label, colour,
                font=bold if is_primary else None,
                outline=True,
            )
            x += w + 4
            if x >= opt.rect.right():
                break
        painter.restore()

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:
        return self._hint(option, index, width=170, lines=1)
