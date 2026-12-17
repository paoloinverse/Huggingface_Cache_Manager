"""SP-06 acceptance tests — MainWindow (offscreen; scans injected via apply_scan).

Covers the subplan test plan: toolbar order, action enabling for each selection
combination, Select All / Unselect All / Select Incomplete-Aborted, filter-box
debounce, move-style toggle persistence, geometry + column-width round-trip,
empty-state page, status-bar labels/tooltips and the red Delete accent.
"""
from __future__ import annotations

import json

import pytest
from PySide6.QtCore import QByteArray, Qt
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QLineEdit

from hf_analyst.config import Config
from hf_analyst.models import CacheScan, CacheState, ModelEntry, MoveStyle
from hf_analyst.scanner import format_bytes, scan_cache
from hf_analyst.ui import main_window as mw_module
from hf_analyst.ui.delegates import RED
from hf_analyst.ui.main_window import MainWindow

GiB = 2 ** 30


def make_model(
    repo: str,
    *,
    state: CacheState = CacheState.COMPLETE,
    logical: int = 0,
    shared: int = 0,
    external: bool = False,
    problems=(),
) -> ModelEntry:
    m = ModelEntry(repo_id=repo)
    m.state = state
    m.size_logical = logical
    m.size_shared = shared
    m.external_symlink = external
    m.problems = list(problems)
    return m


@pytest.fixture
def make_window(qapp, tmp_path):
    """Factory yielding windows with an injected config + temp persistence target."""
    created: list[MainWindow] = []

    def _make(config=None, **kw):
        cfg = config if config is not None else Config()
        w = MainWindow(cfg, config_path=tmp_path / "config.json", **kw)
        created.append(w)
        return w

    yield _make
    for w in created:
        try:
            w.close()
        except Exception:  # pragma: no cover - teardown must never fail the run
            pass


# --------------------------------------------------------------------------- #
# layout & toolbar (req. 1, 2)
# --------------------------------------------------------------------------- #
def test_toolbar_action_order_and_separators(make_window):
    w = make_window()
    acts = w.main_toolbar.actions()
    seps = [i for i, a in enumerate(acts) if a.isSeparator()]
    assert len(seps) == 4  # five groups per req. 1

    texts = [a.text() for a in acts if not a.isSeparator()]
    # the move-style toggle rides along as a trailing widget-action with empty text
    assert texts[-1] == ""
    assert texts[:-1] == [
        "Rescan Cache",
        "Select All",
        "Unselect All",
        "Select Incomplete / Aborted",
        "Expand All",
        "Collapse All",
        "Redownload Incomplete",
        "Move to Hot",
        "Move to Cold",
        "Move Elsewhere…",
        "Delete Selected",
    ]


def test_search_bar_on_second_toolbar_row(make_window):
    w = make_window()
    assert w.edit_search.placeholderText() == "Filter by model, quant or state…"
    # the line edit lives on its own (second) toolbar, not the main one
    assert w.edit_search.parent() is w.filter_toolbar
    assert w.edit_search not in w.main_toolbar.findChildren(QLineEdit)


def test_filter_debounce_150ms(make_window, qtbot, tmp_path):
    w = make_window()
    models = [make_model("acme/qwen-large"), make_model("acme/llama-tiny")]
    w.apply_scan(CacheScan(cache_root=tmp_path, models=models))
    w.show()

    w.edit_search.setText("qwen")
    # not applied synchronously — the 150 ms timer owns that
    assert w.proxy.search_text == ""
    qtbot.waitUntil(lambda: w.proxy.search_text == "qwen", timeout=2000)

    w.edit_search.clear()  # clear-button path fires textChanged too
    qtbot.waitUntil(lambda: w.proxy.search_text == "", timeout=2000)


def test_move_style_toggle_persists_to_config(make_window, tmp_path):
    cfg = Config()
    w = make_window(cfg)
    w.show()
    combo = w.move_style_combo
    assert isinstance(combo, QComboBox)
    assert [combo.itemText(i) for i in range(combo.count())] == [
        "Move & Symlink (keep usable)",
        "Prune & Move (detach)",
    ]
    assert cfg.default_move_style == MoveStyle.SYMLINK

    combo.setCurrentIndex(1)  # → Prune & Move
    assert cfg.default_move_style == MoveStyle.PRUNE

    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["default_move_style"] == "prune"


# --------------------------------------------------------------------------- #
# action enabling (req. 5) & selection helpers
# --------------------------------------------------------------------------- #
def _mixed_scan(tmp_path) -> CacheScan:
    return CacheScan(
        cache_root=tmp_path,
        models=[
            make_model("acme/ok-1"),
            make_model("acme/ok-2", logical=GiB),
            make_model("acme/half", state=CacheState.PARTIAL, logical=2 * GiB),
            make_model("acme/broken-one", state=CacheState.ABORTED, shared=GiB),
        ],
    )


def test_action_enabling_matrix(make_window, tmp_path):
    w = make_window()
    w.apply_scan(_mixed_scan(tmp_path))

    # nothing checked → every dependent action disabled
    for act in (w.act_redownload, w.act_move_hot, w.act_move_cold,
                w.act_move_elsewhere, w.act_delete):
        assert not act.isEnabled(), act.text()

    w.act_select_all.trigger()
    assert w.source_model.stats()["checked_count"] == 4
    for act in (w.act_move_hot, w.act_move_cold, w.act_move_elsewhere, w.act_delete):
        assert act.isEnabled(), act.text()
    # checked set contains PARTIAL/ABORTED models → redownload also enabled
    assert w.act_redownload.isEnabled()

    w.act_unselect_all.trigger()
    assert w.source_model.stats()["checked_count"] == 0
    assert not w.act_delete.isEnabled() and not w.act_redownload.isEnabled()

    w.act_select_incomplete.trigger()
    stats = w.source_model.stats()
    assert stats["checked_count"] == 2
    checked_ids = {m.repo_id for m in w.checked_models()}
    assert checked_ids == {"acme/half", "acme/broken-one"}
    assert w.act_redownload.isEnabled()
    assert w.act_move_hot.isEnabled() and w.act_delete.isEnabled()


def test_select_incomplete_finds_nothing_when_all_complete(make_window, classic_cache):
    scan = scan_cache(classic_cache.root)  # both models COMPLETE
    w = make_window()
    w.apply_scan(scan)
    w.act_select_incomplete.trigger()
    assert w.source_model.stats()["checked_count"] == 0
    assert not w.act_redownload.isEnabled()
    assert not w.act_move_hot.isEnabled()


def test_expand_collapse_actions(make_window, classic_cache):
    scan = scan_cache(classic_cache.root)
    w = make_window()
    w.apply_scan(scan)
    first_org = w.proxy.index(0, 0)
    assert first_org.isValid()

    w.act_expand_all.trigger()
    assert w.tree.isExpanded(first_org)
    w.act_collapse_all.trigger()
    assert not w.tree.isExpanded(first_org)


# --------------------------------------------------------------------------- #
# status bar (req. 4, 10)
# --------------------------------------------------------------------------- #
def test_summary_and_state_count_labels(make_window, tmp_path):
    models = [
        make_model("acme/a"),
        make_model("acme/b", logical=3 * GiB),
        make_model("acme/c", logical=2 * GiB, shared=GiB),          # excl. 1 GiB
        make_model("acme/d", state=CacheState.PARTIAL, logical=GiB),
        make_model("acme/e", state=CacheState.ABORTED, logical=GiB),
        make_model("acme/f"),
    ]
    w = make_window()
    w.apply_scan(CacheScan(cache_root=tmp_path, models=models))

    # a, b, c, f complete · d partial · e aborted
    assert w.lbl_states.text().split("  ") == ["4 ✓", "1 !", "1 ✗"]

    exclusive_total = 0 + 3 * GiB + 1 * GiB + 1 * GiB + 1 * GiB + 0
    w.act_select_all.trigger()
    expected = (
        f"6 models · 6 checked · {format_bytes(exclusive_total)} checked"
    )
    assert w.lbl_summary.text() == expected


def test_state_counts_append_unknown_group(make_window, tmp_path):
    models = [make_model("acme/a"), make_model("acme/b", state=CacheState.UNKNOWN)]
    w = make_window()
    w.apply_scan(CacheScan(cache_root=tmp_path, models=models))
    assert w.lbl_states.text().split("  ") == ["1 ✓", "0 !", "0 ✗", "1 ?"]


def test_root_label_elided_with_tooltip_and_readonly_warning(make_window, tmp_path):
    root = tmp_path / ("deep-" + "x" * 150)
    root.mkdir()
    w = make_window()
    scan = CacheScan(cache_root=root, real_root=root.resolve(), read_only=True, source="default")
    w.apply_scan(scan)

    shown = w.lbl_root.text()
    assert shown != str(root)          # elided, not the raw 150+ char path
    assert "…" in shown and len(shown) < len(str(root))
    tip = w.lbl_root.toolTip()
    assert str(root) in tip            # full path in the tooltip (req. 4/10)
    assert "Discovery rule: default" in tip
    assert "read-only" in tip.lower()


def test_scanned_label_and_tooltip_from_real_scan(make_window, classic_cache):
    scan = scan_cache(classic_cache.root)
    w = make_window()
    w.apply_scan(scan)
    assert w.lbl_scanned.text().startswith("scanned ")
    assert w.lbl_scanned.toolTip()  # ISO timestamp
    assert "Discovery rule: argument" in w.lbl_root.toolTip()


def test_config_warnings_surface_in_statusbar(qapp, tmp_path):
    cfg = Config()
    cfg.load_warnings = ["config: ignoring invalid value for 'weird'"]
    w = MainWindow(cfg, config_path=tmp_path / "c.json")
    assert "invalid value" in w.statusBar().currentMessage()


# --------------------------------------------------------------------------- #
# empty state (req. 9) & scan injection
# --------------------------------------------------------------------------- #
def test_empty_state_page_for_missing_root(make_window, tmp_path):
    w = make_window()
    missing = tmp_path / "missing-hub"
    w.apply_scan(CacheScan(cache_root=missing))
    assert w.stack.currentWidget() is not w.tree
    text = w.empty_label.text()
    assert str(missing) in text
    assert "Settings" in text  # tells the user where to act


def test_tree_page_for_existing_root(make_window, classic_cache):
    scan = scan_cache(classic_cache.root)
    w = make_window()
    w.apply_scan(scan)
    assert w.stack.currentWidget() is w.tree
    assert w.source_model.stats()["total_models"] == 2
    assert w.lbl_summary.text().startswith("2 models · 0 checked · ")
    # req. 4: the progress bar exists but stays hidden until a worker runs (SP-07)
    assert w.progress_bar.isHidden()


def test_menus_match_spec(make_window):
    """req. 6 — exact File/View/Help contents in order."""
    w = make_window()
    top = [a.text() for a in w.menuBar().actions()]
    assert top == ["File", "View", "Help"]

    file_menu = w.menuBar().actions()[0].menu()
    texts = [act.text() if not act.isSeparator() else "<sep>" for act in file_menu.actions()]
    assert texts == [
        "Import Configuration…",
        "Export Configuration…",
        "Reset to Defaults",
        "<sep>",
        "Settings…",
        "Quit",
    ]

    view_texts = [act.text() for act in w.menuBar().actions()[1].menu().actions()]
    assert view_texts == ["Expand All", "Collapse All", "Refresh"]

    help_texts = [act.text() for act in w.menuBar().actions()[2].menu().actions()]
    assert help_texts == ["About"]


def test_start_scan_seam_delegates_to_do_scan(make_window, monkeypatch):
    """req. 8 — start_scan → _start_scan → _do_scan; SP-07 swaps the middle body."""
    w = make_window()
    calls: list[int] = []

    def fake_do_scan():
        calls.append(1)
        return "SENTINEL"

    monkeypatch.setattr(w, "_do_scan", fake_do_scan)
    assert w.start_scan() == "SENTINEL"
    assert calls == [1]
    # the toolbar Rescan action drives the same seam
    w.act_rescan.trigger()
    assert calls == [1, 1]


# --------------------------------------------------------------------------- #
# geometry / widths persistence (req. 7) & error paths
# --------------------------------------------------------------------------- #
def test_geometry_and_column_widths_roundtrip(make_window, tmp_path):
    cfg = Config()
    w = make_window(cfg)
    cfg_path = tmp_path / "config.json"

    w.show()
    w.resize(900, 620)
    QApplication.processEvents()
    w.tree.setColumnWidth(1, 321)
    w.close()  # closeEvent → geometry/state/widths + save

    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert data["column_widths"][1] == 321
    geo = data["window_geometry"]
    assert geo, "window_geometry must be persisted as base64"
    assert not QByteArray.fromBase64(geo.encode("ascii")).isEmpty()

    # a second window boots from the saved config, restores geometry + widths
    cfg2 = Config.load(cfg_path)
    w2 = make_window(cfg2)
    assert w2.tree.columnWidth(1) == 321
    # the offscreen platform clamps a restored width to its own default (800,
    # measured), but the saved height survives verbatim while __init__ defaults
    # to 640 — so restoreGeometry demonstrably ran and applied.
    assert w2.size().height() == 620
    assert w2.size().width() != 1100


def test_close_event_save_error_is_nonfatal(make_window, tmp_path, monkeypatch):
    cfg = Config()
    w = make_window(cfg)
    captured: list[str] = []
    monkeypatch.setattr(w, "_show_error", captured.append, raising=False)

    def raiser(*_a, **_k):
        raise OSError("read-only fs")

    monkeypatch.setattr(cfg, "save", raiser)
    w.show()
    w.close()  # must not raise; the failure routes through _show_error
    assert captured and "read-only fs" in captured[0]


# --------------------------------------------------------------------------- #
# settings wiring & delete accent (req. 5, 7)
# --------------------------------------------------------------------------- #
def test_settings_action_applies_and_rescans(make_window, monkeypatch):
    w = make_window()
    calls: list[int] = []
    monkeypatch.setattr(w, "_do_scan", lambda: calls.append(1))

    class FakeSettingsDialog:
        def __init__(self, config, *, save_path=None, parent=None):
            self.config = config

        def exec(self):  # pretend the user pressed OK
            return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(mw_module, "SettingsDialog", FakeSettingsDialog)
    w.act_settings.trigger()
    assert calls == [1]  # apply_config() → start_scan() → spied _do_scan


def test_delete_button_gets_red_accent(make_window):
    w = make_window()
    w.show()
    QApplication.processEvents()
    btn = w.main_toolbar.widgetForAction(w.act_delete)
    assert btn is not None
    assert RED in btn.styleSheet()  # delegates.RED == "#E74C3C"


# --------------------------------------------------------------------------- #
# problems dialog wiring (req. 14 + states-label affordance)
# --------------------------------------------------------------------------- #
def test_make_problems_dialog_pool_selection(make_window, tmp_path):
    models = [
        make_model("acme/a", state=CacheState.PARTIAL, problems=["incomplete download: x"]),
        make_model("acme/b", state=CacheState.ABORTED, problems=["broken symlink: y"]),
        make_model("acme/c"),
    ]
    w = make_window()
    w.apply_scan(CacheScan(cache_root=tmp_path, models=models))

    # nothing checked → pool is every scanned model
    dlg = w.make_problems_dialog()
    assert dlg.table.rowCount() == 2

    # one checked → pool is exactly the checked models
    w.source_model.set_checked(["acme/b"])
    dlg2 = w.make_problems_dialog()
    assert dlg2.table.rowCount() == 1
    assert dlg2.table.item(0, 0).text() == "acme/b"


def test_states_label_click_opens_problems(make_window, qtbot, tmp_path, monkeypatch):
    models = [make_model("acme/a", state=CacheState.PARTIAL, problems=["p1"])]
    w = make_window()
    w.apply_scan(CacheScan(cache_root=tmp_path, models=models))

    opened: list[int] = []
    monkeypatch.setattr(w, "show_problems", lambda: opened.append(1), raising=False)
    qtbot.mouseClick(w.lbl_states, Qt.MouseButton.LeftButton)
    assert opened == [1]
