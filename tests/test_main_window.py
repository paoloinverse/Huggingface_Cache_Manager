"""SP-06 acceptance tests — MainWindow (offscreen; scans injected via apply_scan).

Covers the subplan test plan: toolbar order, action enabling for each selection
combination, Select All / Unselect All / Select Incomplete-Aborted, filter-box
debounce, move-style toggle persistence, geometry + column-width round-trip,
empty-state page, status-bar labels/tooltips and the red Delete accent.
"""
from __future__ import annotations

import json
import threading
import os
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QByteArray, Qt
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QLineEdit

from hf_analyst.config import Config
from hf_analyst.models import CacheScan, CacheState, ModelEntry, MoveStyle
from hf_analyst.scanner import format_bytes, scan_cache
from hf_analyst.ui import main_window as mw_module
from hf_analyst.ui.delegates import RED
from hf_analyst.ui.main_window import MainWindow
from tests.conftest import link_hops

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


# --------------------------------------------------------------------------- #
# SP-07 worker integration — start_scan is asynchronous through the TaskRunner
# --------------------------------------------------------------------------- #
def _pump(app, predicate, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.002)
    return bool(predicate())


def _isolated_cfg(tmp_path) -> Config:
    """Config pointing at an existing-but-empty hub dir (instant, isolated scan)."""
    cfg = Config()
    hub = tmp_path / "hub"
    hub.mkdir(exist_ok=True)
    cfg.cache_root_override = str(hub)
    cfg.auto_roots = False       # SP-14: keep multi-root scans independent of the real home
    return cfg


def test_start_scan_submits_async_via_task_runner(make_window, tmp_path, monkeypatch):
    """SP-07 req. 10 — start_scan submits a ScanWorker instead of blocking.

    Replaces SP-06's ``test_start_scan_seam_delegates_to_do_scan``: the seam's
    docstring itself anticipated this swap ("SP-07 replaces the middle body").
    """
    app = QApplication.instance()
    w = make_window(config=_isolated_cfg(tmp_path))

    submitted: list[tuple] = []
    real_submit = w.runner.submit_scan

    def spy_submit(cache_root, config=None):
        submitted.append((cache_root, config is w.config))
        return real_submit(cache_root, config)

    monkeypatch.setattr(w.runner, "submit_scan", spy_submit)

    worker = w.start_scan()
    assert submitted == [(None, True)]      # None root ⇒ discovery via config (SP-06 semantics)
    assert worker is not None and w.runner.busy

    # busy gating (req. 10): actions off, progress bar + Cancel visible
    assert not w.act_rescan.isEnabled()
    assert not w.btn_cancel.isHidden()
    assert not w.progress_bar.isHidden()
    # a second start_scan while busy is a guarded no-op
    assert w.start_scan() is None

    # the async result lands via scanFinished → apply_scan, UI un-busy afterwards
    assert _pump(app, lambda: not w.runner.busy and w.scan is not None)
    assert w.act_rescan.isEnabled()
    assert w.btn_cancel.isHidden() and w.progress_bar.isHidden()


def test_busy_ui_gating_and_cancel_during_slow_scan(make_window, tmp_path, monkeypatch):
    """Progress bar shows during a real (slowed) multi-root scan; Cancel stops the UI."""
    app = QApplication.instance()
    release = threading.Event()

    def slow_scan(root, config=None, mounts=None, *, root_id="", root_kind=None):
        deadline = time.monotonic() + 5.0
        while not release.is_set() and time.monotonic() < deadline:
            time.sleep(0.005)
        return CacheScan(cache_root=Path(str(root)) if root else Path("/x"))

    import hf_analyst.multiscan as multiscan_mod

    monkeypatch.setattr(multiscan_mod, "scan_cache", slow_scan)
    w = make_window(config=_isolated_cfg(tmp_path))

    w.start_scan()
    # SP-14: per-root progress is mapped to a percent (0..100) — wait for the
    # relayed "scanning <label>" emit to reach the status bar/message.
    assert _pump(
        app,
        lambda: w.progress_bar.maximum() == 100 and "scanning" in w.statusBar().currentMessage(),
    ), "per-root progress emit never arrived"
    assert not w.progress_bar.isHidden()
    assert not w.act_rescan.isEnabled()
    assert not w.act_delete.isEnabled()
    assert not w.btn_cancel.isHidden()

    # user hits Cancel: token set, and when the fake scan returns its result is
    # dropped ⇒ no apply_scan, but the busy UI must clear with "Scan cancelled"
    w.btn_cancel.click()
    release.set()
    assert _pump(app, lambda: not w.runner.busy)
    assert w.scan is None                       # result discarded (req. 2 semantics)
    assert w.statusBar().currentMessage() == "Scan cancelled"
    assert w.act_rescan.isEnabled() and w.btn_cancel.isHidden()


def test_operation_failure_routes_to_error_box(make_window, monkeypatch, tmp_path):
    """req. 10 — operationFailed → error box (overridable) + busy UI cleared."""
    app = QApplication.instance()
    w = make_window(config=_isolated_cfg(tmp_path))

    captured: list[str] = []
    monkeypatch.setattr(w, "_show_error", captured.append)

    def boom(rep, tok):
        raise ValueError("boom-op")

    w.start_operation(boom, label="failing-op")   # SP-08/09 entry point
    assert _pump(app, lambda: bool(captured) and not w.runner.busy)
    assert "ValueError" in captured[0] and "boom-op" in captured[0]
    assert w.act_rescan.isEnabled()
    assert w.progress_bar.isHidden() and w.btn_cancel.isHidden()


def test_close_during_busy_operation_asks_user(make_window, monkeypatch, tmp_path):
    """req. 11 — still busy after the grace period ⇒ user confirms before quitting."""
    app = QApplication.instance()
    w = make_window(config=_isolated_cfg(tmp_path))

    gate = threading.Event()

    def blocker(rep, tok):
        deadline = time.monotonic() + 5.0
        while not (gate.is_set() or tok.is_cancelled()) and time.monotonic() < deadline:
            time.sleep(0.01)
        return None

    w.start_operation(blocker, label="stuck-op")
    # start_operation gates the busy UI immediately (req. 10)
    assert not w.act_rescan.isEnabled() and not w.btn_cancel.isHidden()
    asked: list[str] = []
    # pretend the 5 s grace period expired without the pool going idle,
    # and the user answers "No" — the window must stay open
    monkeypatch.setattr(w.runner, "wait", lambda timeout_ms=5000: False)
    monkeypatch.setattr(w, "_ask_shutdown", lambda text: (asked.append(text), False)[1])

    w.close()
    assert asked and "still running" in asked[0]

    # let the operation wind down so teardown/close is clean; a second close
    # proceeds silently (``_shutdown_workers`` short-circuits when idle — no
    # patched ``wait``/ask needed anymore)
    gate.set()
    assert _pump(app, lambda: not w.runner.busy)
    w.close()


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
def test_settings_action_applies_and_rescans(make_window, monkeypatch, tmp_path):
    w = make_window(config=_isolated_cfg(tmp_path))
    calls: list[int] = []
    real_submit = w.runner.submit_scan

    def spy_submit(cache_root, config=None):  # SP-07: async submit replaces _do_scan spying
        calls.append(1)
        return real_submit(cache_root, config)

    monkeypatch.setattr(w.runner, "submit_scan", spy_submit)

    class FakeSettingsDialog:
        def __init__(self, config, *, save_path=None, parent=None):
            self.config = config

        def exec(self):  # pretend the user pressed OK
            return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(mw_module, "SettingsDialog", FakeSettingsDialog)
    w.act_settings.trigger()
    assert calls == [1]  # apply_config() → start_scan() → runner.submit_scan (SP-07)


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


# --------------------------------------------------------------------------- #
# SP-08 — move wiring: _on_move → TaskRunner op → engine → rescan (reqs. 16/17)
# The dialog *modality* itself is covered by the SP-06 suite; these tests drive
# the confirmed request path end-to-end on synthetic caches and stub out the
# follow-up scan where the transient status text is the assertion target.
# --------------------------------------------------------------------------- #
def _check_one(w, repo_id):
    w.source_model.set_checked([repo_id])
    checked = w.checked_models()
    assert [m.repo_id for m in checked] == [repo_id]
    return checked[0]


def test_move_to_cold_end_to_end(make_window, shared_blob_cache, tmp_path):
    app = QApplication.instance()
    qwen_repo = "unsloth/Qwen4-35B-A3B-GGUF"
    dest_root = tmp_path / "cold"
    dest_root.mkdir()
    cfg = Config()
    cfg.cold_storage_path = str(dest_root)
    w = make_window(config=cfg)
    w.apply_scan(scan_cache(shared_blob_cache.root, cfg))

    from hf_analyst.ui.dialogs import MoveRequest

    entry = _check_one(w, qwen_repo)
    rescans: list[int] = []
    w.start_scan = lambda: rescans.append(1)   # hook's rescan (req. 16), stubbed for clarity

    w._on_move(MoveRequest(models=[entry], dest_root=dest_root, style=MoveStyle.SYMLINK))
    assert _pump(app, lambda: not w.runner.busy)

    # the cache entry is now a symlink to the destination; nothing else moved
    link = shared_blob_cache.root / "models--unsloth--Qwen4-35B-A3B-GGUF"
    dest_model_dir = dest_root / "unsloth" / "Qwen4-35B-A3B-GGUF"
    assert link.is_symlink()
    assert os.readlink(link) == str(dest_model_dir)
    assert (dest_model_dir / "blobs").is_dir()
    for other in ("models--nokeepai--Qwen4-35B-A3B-Unbound-GGUF",
                  "models--unsloth--bge-small-en-v1.5"):
        assert not (shared_blob_cache.root / other).is_symlink()
    # req. 16: rescan submitted after operationFinished; status line exact shape
    assert rescans == [1]
    assert w.statusBar().currentMessage().startswith("Moved 1 model, ")
    # a *configured tier* destination is NOT remembered as custom (req. 17)
    assert cfg.last_custom_move_dir is None


def test_move_prune_custom_dir_remembered_and_persisted(make_window, classic_cache, tmp_path):
    app = QApplication.instance()
    from hf_analyst.ui.dialogs import MoveRequest

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    cfg = Config()   # no hot/cold configured → this destination counts as custom
    w = make_window(config=cfg)
    w.apply_scan(scan_cache(classic_cache.root))

    entry = _check_one(w, "acme/tiny-bert")
    rescans: list[int] = []
    w.start_scan = lambda: rescans.append(1)

    w._on_move(MoveRequest(models=[entry], dest_root=elsewhere,
                           style=MoveStyle.PRUNE))
    assert _pump(app, lambda: not w.runner.busy)

    # PRUNE detached the model: source dir gone, destination self-contained
    assert not (classic_cache.root / "models--acme--tiny-bert").exists()
    dest = elsewhere / "acme" / "tiny-bert"
    for e in sorted((dest / "snapshots").rglob("*")):
        if e.is_symlink():
            assert link_hops(e) == 1 and e.is_file()
    # req. 17: custom destination remembered AND persisted to the config file
    assert cfg.last_custom_move_dir == str(elsewhere)
    data = json.loads((tmp_path / "config.json").read_text())
    assert data.get("last_custom_move_dir") == str(elsewhere)
    assert rescans == [1]


def test_move_blocked_surfaces_reason_in_error_box(make_window, classic_cache,
                                                    tmp_path, monkeypatch):
    app = QApplication.instance()
    import shutil as _shutil_mod
    from types import SimpleNamespace

    from hf_analyst.ui.dialogs import MoveRequest

    cfg = Config()
    w = make_window(config=cfg)
    w.apply_scan(scan_cache(classic_cache.root))
    entry = _check_one(w, "acme/tiny-gpt")

    captured: list[str] = []
    monkeypatch.setattr(w, "_show_error", captured.append)
    # every destination filesystem reports zero free bytes → preflight refuses
    monkeypatch.setattr(_shutil_mod, "disk_usage",
                        lambda p: SimpleNamespace(total=1, used=0, free=0))

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    w._on_move(MoveRequest(models=[entry], dest_root=elsewhere,
                           style=MoveStyle.PRUNE))
    assert _pump(app, lambda: bool(captured) and not w.runner.busy)
    # req. 16 — failure shows an error box carrying the MoveBlocked code+reason
    assert "insufficient_space" in captured[0]
    assert "MoveBlocked" in captured[0]
    # nothing was created or touched
    assert not (elsewhere / "acme").exists()
    assert (classic_cache.root / "models--acme--tiny-gpt").is_dir()
    assert w.act_rescan.isEnabled() and w.progress_bar.isHidden()


def test_move_hot_unconfigured_opens_settings_first(make_window, classic_cache,
                                                     tmp_path, monkeypatch):
    cfg = Config()   # hot path unset → req. 16 demands Settings… before MoveDialog
    w = make_window(config=cfg)
    w.apply_scan(scan_cache(classic_cache.root))
    w.source_model.check_all()

    opened: list[str] = []

    class FakeSettingsDialog:
        effect = "reject"          # reject | configure | accept-nothing

        def __init__(self, config, *, save_path=None, parent=None):
            opened.append("settings")

        def exec(self):
            if self.effect == "configure":
                cfg.hot_storage_path = str(tmp_path / "hot-now")   # user fills it in
            return int(QDialog.DialogCode.Rejected if self.effect == "reject"
                       else QDialog.DialogCode.Accepted)

    class FakeMoveDialog:
        def __init__(self, models, config, *, preset=None, parent=None, scan=None):
            opened.append(f"move:{preset}")

        def exec(self):
            return int(QDialog.DialogCode.Rejected)   # user cancels the picker

        def build_request(self):  # pragma: no cover - never reached
            raise AssertionError("unreachable")

    monkeypatch.setattr(mw_module, "SettingsDialog", FakeSettingsDialog)
    monkeypatch.setattr(mw_module, "MoveDialog", FakeMoveDialog)

    # (a) user cancels Settings → nothing further happens
    FakeSettingsDialog.effect = "reject"
    w._open_move("hot")
    assert opened == ["settings"] and cfg.hot_storage_path is None

    # (b) user configures hot storage in the dialog → MoveDialog opens with preset
    opened.clear()
    FakeSettingsDialog.effect = "configure"
    w._open_move("hot")
    assert opened == ["settings", "move:hot"]
    assert cfg.hot_storage_path == str(tmp_path / "hot-now")

    # (c) Settings accepted but the path still empty → status hint, no MoveDialog
    cfg.hot_storage_path = None
    FakeSettingsDialog.effect = "accept-nothing"
    opened.clear()
    w._open_move("hot")
    assert opened == ["settings"]
    assert "not configured" in w.statusBar().currentMessage()



# --------------------------------------------------------------------------- #
# SP-09 — delete & redownload wiring (reqs. 8, acceptance)
# The dialog *modality* is covered by the SP-06/SP-09 suites; these tests drive
# the confirmed request paths end-to-end on synthetic caches.
# --------------------------------------------------------------------------- #
def test_delete_end_to_end_through_engine(make_window, classic_cache):
    app = QApplication.instance()
    root = classic_cache.root
    w = make_window()
    w.apply_scan(scan_cache(root))
    entry = _check_one(w, "acme/tiny-bert")
    rescans: list[int] = []
    w.start_scan = lambda: rescans.append(1)      # after-hook rescan, stubbed

    from hf_analyst.ui.dialogs import DeleteRequest

    w._on_delete(DeleteRequest(models=[entry], delete_targets=set(), confirmed=True))
    assert _pump(app, lambda: not w.runner.busy)

    assert not (root / "models--acme--tiny-bert").exists()
    assert (root / "models--acme--tiny-gpt").is_dir()          # sibling untouched
    assert rescans == [1]
    msg = w.statusBar().currentMessage()
    assert msg.startswith("Deleted 1 model, ") and "freed" in msg
    assert w.act_rescan.isEnabled() and w.progress_bar.isHidden()


def test_delete_external_model_choice_unlinks_target(make_window, external_model_cache):
    app = QApplication.instance()
    root = external_model_cache.root
    w = make_window()
    scan = scan_cache(root)
    w.apply_scan(scan)
    entry = _check_one(w, "acme/moved-model")
    target = entry.real_path
    w.start_scan = lambda: None

    from hf_analyst.ui.dialogs import DeleteRequest

    # the dialog's "unlink + delete target data" radio → repo id in delete_targets
    w._on_delete(DeleteRequest(models=[entry], delete_targets={"acme/moved-model"},
                               confirmed=True))
    assert _pump(app, lambda: not w.runner.busy)
    assert not os.path.lexists(root / "models--acme--moved-model")
    assert not target.exists()


def test_delete_external_model_default_unlinks_only(make_window, external_model_cache):
    app = QApplication.instance()
    root = external_model_cache.root
    w = make_window()
    w.apply_scan(scan_cache(root))
    entry = _check_one(w, "acme/moved-model")
    target = entry.real_path
    w.start_scan = lambda: None

    from hf_analyst.ui.dialogs import DeleteRequest

    w._on_delete(DeleteRequest(models=[entry], delete_targets=set(), confirmed=True))
    assert _pump(app, lambda: not w.runner.busy)
    assert not os.path.lexists(root / "models--acme--moved-model")
    assert target.is_dir() and (target / "blobs").is_dir()    # data intact


def test_delete_unconfirmed_request_is_refused_without_deleting(make_window,
                                                               classic_cache,
                                                               monkeypatch):
    app = QApplication.instance()
    root = classic_cache.root
    w = make_window()
    w.apply_scan(scan_cache(root))
    entry = _check_one(w, "acme/tiny-bert")
    captured: list[str] = []
    monkeypatch.setattr(w, "_show_error", captured.append)
    rescans: list[int] = []
    w.start_scan = lambda: rescans.append(1)

    from hf_analyst.ui.dialogs import DeleteRequest

    w._on_delete(DeleteRequest(models=[entry], delete_targets=set(), confirmed=False))
    assert _pump(app, lambda: bool(captured) and not w.runner.busy)

    assert "DeleteNotConfirmed" in captured[0]
    assert (root / "models--acme--tiny-bert").is_dir()          # nothing deleted
    assert rescans == []
    assert w.act_rescan.isEnabled() and w.progress_bar.isHidden()


def test_redownload_wiring_runs_per_model_and_rescans(make_window, partial_cache,
                                                      monkeypatch):
    import hf_analyst.operations as op_module

    app = QApplication.instance()
    root = partial_cache.root
    calls: list[dict] = []

    def fake_snapshot_download(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        calls.append({"repo_id": repo_id, "cache_dir": cache_dir, "revision": revision})
        model_dir = Path(cache_dir) / "models--acme--half-downloaded"
        for inc in model_dir.glob("blobs/*.incomplete"):
            inc.unlink()
        for lock in (Path(cache_dir) / ".locks" / "models--acme--half-downloaded").glob("*.lock"):
            lock.unlink()

    monkeypatch.setattr(op_module, "snapshot_download", fake_snapshot_download)

    w = make_window()
    scan = scan_cache(root)
    assert scan.models[0].state is CacheState.PARTIAL
    w.apply_scan(scan)
    w.source_model.set_checked(["acme/half-downloaded"])
    assert w.act_redownload.isEnabled()

    seen_ids: list[list[str]] = []
    w.redownloadRequested.connect(lambda ids: seen_ids.append(list(ids)))
    rescans: list[int] = []
    w.start_scan = lambda: rescans.append(1)

    w._on_redownload()
    assert _pump(app, lambda: not w.runner.busy)

    assert seen_ids == [["acme/half-downloaded"]]
    assert calls == [{"repo_id": "acme/half-downloaded",
                      "cache_dir": str(root), "revision": "main"}]
    assert rescans == [1]
    msg = w.statusBar().currentMessage()
    assert msg.startswith("Redownloaded 1 model, ") and " in " in msg
    # the partial markers are gone → a fresh scan reports COMPLETE (req. 8)
    assert scan_cache(root).models[0].state is CacheState.COMPLETE


def test_redownload_failure_surfaces_error_box_and_still_rescans(make_window,
                                                                 partial_cache,
                                                                 monkeypatch):
    import hf_analyst.operations as op_module

    app = QApplication.instance()
    root = partial_cache.root

    def offline(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        raise ConnectionError("network unreachable")

    monkeypatch.setattr(op_module, "snapshot_download", offline)
    w = make_window()
    w.apply_scan(scan_cache(root))
    w.source_model.set_checked(["acme/half-downloaded"])
    captured: list[str] = []
    monkeypatch.setattr(w, "_show_error", captured.append)
    rescans: list[int] = []
    w.start_scan = lambda: rescans.append(1)

    w._on_redownload()
    assert _pump(app, lambda: bool(captured) and not w.runner.busy)

    assert "ConnectionError" in captured[0] and "network unreachable" in captured[0]
    assert "error(s)" in w.statusBar().currentMessage()
    assert rescans == [1]
    # nothing was deleted by the failed redownload
    assert (root / "models--acme--half-downloaded").is_dir()
    assert w.act_rescan.isEnabled() and w.progress_bar.isHidden()


# --------------------------------------------------------------------------- #
# SP-14 — multi-root UI, dynamic tree bar, root menus, per-root operations
# --------------------------------------------------------------------------- #
from hf_analyst.models import LayoutKind, ModelRoot, RootKind
from hf_analyst.multiscan import scan_roots
from hf_analyst.roots import make_root
from tests.conftest import add_lock, build_model, sha256_of


@pytest.fixture
def ui_multi_scan(classic_cache, lmstudio_models, generic_models):
    """3-root scan: HF (2 complete), LM Studio (1 complete + 1 partial), generic folder."""
    roots = [
        make_root(RootKind.HF_CACHE, classic_cache.root, source="test"),
        make_root(RootKind.LMSTUDIO, lmstudio_models, source="test"),
        make_root(RootKind.MODELS_FOLDER, generic_models, source="test"),
    ]
    return scan_roots(roots), roots


def _chip(w, root_id):
    return w.root_chips[root_id]


def _proxy_root_index(w, root_id):
    src = w.source_model.index_for_root(root_id)
    return w.proxy.mapFromSource(src)


def _ro_scan(tmp_path):
    """Synthetic scan: one read-only HF root (PARTIAL model) + one writable folder root."""
    hub = tmp_path / "ro_hub"
    hub.mkdir()
    ro_root = ModelRoot(
        id="hf_cache:ro", kind=RootKind.HF_CACHE, path=hub, label="Read-only HF",
        layout=LayoutKind.HF_HUB, exists=True, read_only=True, model_count=1,
    )
    ro_model = ModelEntry(
        repo_id="acme/ro-partial", org="acme", name="ro-partial",
        path=hub / "models--acme--ro-partial",
        state=CacheState.PARTIAL, size_logical=GiB,
        root_id=ro_root.id, root_kind=RootKind.HF_CACHE, layout=LayoutKind.HF_HUB,
    )
    lm = tmp_path / "lm"
    (lm / "pub" / "m").mkdir(parents=True)
    lm_root = ModelRoot(
        id="lmstudio:lm", kind=RootKind.LMSTUDIO, path=lm, label="LM Studio models",
        layout=LayoutKind.PUBLISHER_MODEL, exists=True, model_count=1,
    )
    lm_model = ModelEntry(
        repo_id="pub/lm-partial", org="pub", name="lm-partial",
        path=lm / "pub" / "lm-partial",
        state=CacheState.PARTIAL, size_logical=GiB,
        root_id=lm_root.id, root_kind=RootKind.LMSTUDIO,
        layout=LayoutKind.PUBLISHER_MODEL,
    )
    scan = CacheScan(
        cache_root=hub, models=[ro_model, lm_model], roots=[ro_root, lm_root],
        total_unique_bytes=2 * GiB, total_logical_bytes=2 * GiB,
    )
    return scan, ro_root, ro_model, lm_root, lm_model


# --------------------------------------------------------------------------- #
# tree bar: chips, filtering, dynamic add/remove
# --------------------------------------------------------------------------- #
def test_multi_root_tree_rows_and_chips(make_window, ui_multi_scan):
    scan, roots = ui_multi_scan
    w = make_window()
    w.apply_scan(scan)

    # one root row per tree, chips built in scan.roots order
    assert w.source_model.root_ids() == [r.id for r in roots]
    assert list(w.root_chips) == [r.id for r in roots]
    assert w.tree_bar.objectName() == "treeToolBar"
    assert w._all_chip.text() == "All trees"
    assert w._all_chip.isChecked() is True
    assert w.btn_add_tree.objectName() == "btn_add_tree"
    assert w.btn_manage_trees.objectName() == "btn_manage_trees"
    assert w.btn_add_tree.menu() is w.add_tree_menu
    assert [a.text() for a in w.add_tree_menu.actions()] == [
        "Hugging Face cache…", "Models folder…", "Unsloth Studio models…",
        "LM Studio models…",
    ]

    hf_root, lm_root, gen_root = roots
    hf_chip = _chip(w, hf_root.id)
    lm_chip = _chip(w, lm_root.id)
    assert hf_chip.objectName() == f"chip_root_{hf_root.id}"
    assert hf_chip.text() == f"Hugging Face cache ({hf_root.model_count})"
    assert lm_chip.text() == f"LM Studio models ({lm_root.model_count})"
    assert not hf_chip.icon().isNull()
    tip = hf_chip.toolTip()
    assert str(hf_root.path) in tip and "Models:" in tip and "Source:" in tip
    # first load expands every root row so orgs/models are visible immediately
    for root in roots:
        assert w.tree.isExpanded(_proxy_root_index(w, root.id)), root.id


def test_chip_click_filters_and_all_trees_restores(make_window, ui_multi_scan):
    scan, roots = ui_multi_scan
    w = make_window()
    w.apply_scan(scan)
    lm_root = roots[1]

    _chip(w, lm_root.id).click()
    assert w.proxy.root_filter == lm_root.id
    assert w.proxy.rowCount() == 1                       # only that root subtree
    assert _chip(w, lm_root.id).isChecked() is True
    assert w._all_chip.isChecked() is False

    w._all_chip.click()
    assert w.proxy.root_filter is None
    assert w._all_chip.isChecked() is True
    assert w.proxy.rowCount() == len(roots)


def test_missing_root_chip_greyed_with_warning(make_window, tmp_path):
    w = make_window()
    missing = tmp_path / "gone"
    missing_root = ModelRoot(
        id="hf_cache:gone", kind=RootKind.HF_CACHE, path=missing, label="Missing HF",
        layout=LayoutKind.HF_HUB, exists=False, model_count=0,
        problems=["path does not exist"],
    )
    w.apply_scan(CacheScan(cache_root=missing, models=[], roots=[missing_root]))
    chip = _chip(w, missing_root.id)
    assert "missing" in chip.toolTip().lower()
    assert "does not exist" in chip.toolTip()
    assert GREY_HEX in chip.styleSheet()


GREY_HEX = "#7F8C8D"


def test_add_tree_flow_persists_config_and_rescans(make_window, tmp_path, monkeypatch):
    from PySide6 import QtWidgets

    w = make_window(config=_isolated_cfg(tmp_path))
    folder = tmp_path / "my_models"
    folder.mkdir()
    rescans: list[int] = []
    w.start_scan = lambda: rescans.append(1)
    monkeypatch.setattr(
        QtWidgets.QFileDialog, "getExistingDirectory",
        staticmethod(lambda *a, **k: str(folder)),
    )
    w.add_tree_actions[RootKind.MODELS_FOLDER].trigger()
    assert rescans == [1]
    assert any(
        e.get("kind") == RootKind.MODELS_FOLDER.value and e.get("path") == str(folder)
        for e in w.config.extra_roots
    )
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert any(e.get("path") == str(folder) for e in saved["extra_roots"])

    # second add of the same folder → rejected with the exact status message
    assert w.add_root(RootKind.MODELS_FOLDER, folder) is False
    assert "Tree already added" in w.statusBar().currentMessage()
    assert len([e for e in w.config.extra_roots if e.get("path") == str(folder)]) == 1


def test_add_tree_uses_overrides_for_unsloth_lmstudio_and_hf(make_window, tmp_path):
    w = make_window(config=Config(auto_roots=False))
    rescans: list[int] = []
    w.start_scan = lambda: rescans.append(1)
    u = tmp_path / "unsloth_x"
    lm = tmp_path / "lm_x"
    hub = tmp_path / "hub_x"
    for p in (u, lm, hub):
        p.mkdir()
    assert w.add_root(RootKind.UNSLOTH, u) is True
    assert w.config.unsloth_models_path == str(u)
    assert w.add_root(RootKind.LMSTUDIO, lm) is True
    assert w.config.lmstudio_models_path == str(lm)
    assert w.add_root(RootKind.HF_CACHE, hub) is True
    assert w.config.cache_root_override == str(hub)
    # second Unsloth add (override already set) goes to extra_roots instead
    u2 = tmp_path / "unsloth_y"
    u2.mkdir()
    assert w.add_root(RootKind.UNSLOTH, u2) is True
    assert any(
        e.get("kind") == RootKind.UNSLOTH.value and e.get("path") == str(u2)
        for e in w.config.extra_roots
    )
    assert len(rescans) == 4


def test_add_root_duplicate_focuses_existing_chip(make_window, ui_multi_scan):
    scan, roots = ui_multi_scan
    w = make_window()
    w.apply_scan(scan)
    lm_root = roots[1]
    rescans: list[int] = []
    w.start_scan = lambda: rescans.append(1)

    assert w.add_root(RootKind.MODELS_FOLDER, lm_root.path) is False
    assert "Tree already added" in w.statusBar().currentMessage()
    assert w.proxy.root_filter == lm_root.id      # chip focused
    assert rescans == []


def test_remove_and_hide_root_flows(make_window, tmp_path):
    w = make_window(config=Config(auto_roots=False))
    rescans: list[int] = []
    w.start_scan = lambda: rescans.append(1)

    folder = tmp_path / "extra_models"
    folder.mkdir()
    w.config.extra_roots = [{"kind": "models_folder", "path": str(folder), "enabled": True}]
    user_root = make_root(RootKind.MODELS_FOLDER, folder, source="user", user_defined=True)
    user_scan = scan_roots([user_root])
    w.apply_scan(user_scan)

    menu = w.build_root_context_menu(user_root)
    assert [a.text() for a in menu.actions()] == ["Rescan", "Copy path", "Edit path…", "Remove tree"]
    w._ctx_remove_or_hide_root(user_root)
    assert w.config.extra_roots == []
    assert rescans == [1]
    assert (tmp_path / "config.json").is_file()

    # auto root → Hide tree (disabled_root_ids); a second call shows it again
    hub = tmp_path / "hub2"
    hub.mkdir()
    auto_root = make_root(RootKind.HF_CACHE, hub, source="default")
    w.apply_scan(scan_roots([auto_root]))
    menu2 = w.build_root_context_menu(auto_root)
    assert [a.text() for a in menu2.actions()][-1] == "Hide tree"
    w._ctx_remove_or_hide_root(auto_root)
    assert auto_root.id in w.config.disabled_root_ids
    menu3 = w.build_root_context_menu(auto_root)
    assert [a.text() for a in menu3.actions()][-1] == "Show tree"
    w._ctx_remove_or_hide_root(auto_root)
    assert auto_root.id not in w.config.disabled_root_ids

    # override root → Remove tree clears the override
    w.config.cache_root_override = str(hub)
    override_root = make_root(RootKind.HF_CACHE, hub, source="config_override")
    w.apply_scan(scan_roots([override_root]))
    menu4 = w.build_root_context_menu(override_root)
    assert [a.text() for a in menu4.actions()][-1] == "Remove tree"
    w._ctx_remove_or_hide_root(override_root)
    assert w.config.cache_root_override is None


def test_root_context_menu_edit_and_copy(make_window, tmp_path, monkeypatch):
    from PySide6 import QtWidgets

    w = make_window(config=Config(auto_roots=False))
    rescans: list[int] = []
    w.start_scan = lambda: rescans.append(1)
    folder = tmp_path / "models_a"
    folder.mkdir()
    new_folder = tmp_path / "models_b"
    new_folder.mkdir()
    w.config.extra_roots = [{"kind": "models_folder", "path": str(folder), "enabled": True}]
    root = make_root(RootKind.MODELS_FOLDER, folder, source="user", user_defined=True)
    w.apply_scan(scan_roots([root]))

    # Copy path → status message with the path
    w._ctx_copy_root_path(root)
    assert str(folder) in w.statusBar().currentMessage()

    # Edit path… → directory picker updates the extra_roots entry + rescan
    monkeypatch.setattr(
        QtWidgets.QFileDialog, "getExistingDirectory",
        staticmethod(lambda *a, **k: str(new_folder)),
    )
    w._ctx_edit_root_path(root)
    assert w.config.extra_roots[0]["path"] == str(new_folder)
    assert rescans == [1]

    # Rescan action triggers a scan too
    w._ctx_rescan_root(root)
    assert rescans == [1, 1]


def test_manage_trees_button_opens_roots_dialog_and_rescans(make_window, tmp_path, monkeypatch):
    w = make_window(config=_isolated_cfg(tmp_path))
    opened: list[int] = []
    calls: list[int] = []
    real_submit = w.runner.submit_scan

    def spy_submit(cache_root=None, config=None, **kw):
        calls.append(1)
        return real_submit(cache_root, config)

    monkeypatch.setattr(w.runner, "submit_scan", spy_submit)

    class FakeRootsDialog:
        def __init__(self, config, *, save_path=None, parent=None, **kw):
            opened.append(1)

        def exec(self):
            return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(mw_module, "RootsDialog", FakeRootsDialog)
    w.btn_manage_trees.click()
    assert opened == [1]
    assert calls == [1]          # apply_config() → rescan


# --------------------------------------------------------------------------- #
# expansion preservation
# --------------------------------------------------------------------------- #
def test_expansion_preserved_across_rescan(make_window, ui_multi_scan):
    scan, roots = ui_multi_scan
    w = make_window()
    w.apply_scan(scan)
    hf_root, lm_root, gen_root = roots
    lm_idx = _proxy_root_index(w, lm_root.id)
    assert w.tree.isExpanded(lm_idx)
    w.tree.collapse(lm_idx)
    assert not w.tree.isExpanded(lm_idx)

    w.apply_scan(scan)      # rescan with the same roots
    assert not w.tree.isExpanded(_proxy_root_index(w, lm_root.id))
    assert w.tree.isExpanded(_proxy_root_index(w, hf_root.id))

    # a newly added root expands by default
    extra = make_root(RootKind.HF_CACHE_EXTERNAL, scan.roots[0].path.parent / "extra", source="user", user_defined=True)
    scan2 = CacheScan(cache_root=scan.cache_root, models=list(scan.models), roots=list(roots) + [extra])
    w.apply_scan(scan2)
    assert w.tree.isExpanded(_proxy_root_index(w, extra.id))
    assert not w.tree.isExpanded(_proxy_root_index(w, lm_root.id))


# --------------------------------------------------------------------------- #
# status bar: aggregate counts + per-root tooltip + RO message
# --------------------------------------------------------------------------- #
def test_status_bar_multi_root_aggregate_and_tooltip(make_window, ui_multi_scan):
    scan, roots = ui_multi_scan
    w = make_window()
    w.apply_scan(scan)

    assert w.lbl_root.text().startswith(f"{len(roots)} trees · ")
    tip = w.lbl_root.toolTip()
    for root in roots:
        assert root.display_name in tip
        assert str(root.path) in tip
        assert "rule test" in tip
        assert f"{root.model_count} model(s)" in tip
    assert f"Trees ({len(roots)}):" in tip
    total = len(scan.models)
    assert w.lbl_summary.text().startswith(f"{total} models · 0 checked · ")
    # state counts aggregate across roots
    assert "✓" in w.lbl_states.text()
    assert w.lbl_scanned.text().startswith("scanned ")


def test_readonly_root_chip_tooltip_and_status_message(make_window, tmp_path):
    scan, ro_root, ro_model, lm_root, lm_model = _ro_scan(tmp_path)
    w = make_window()
    w.apply_scan(scan)
    chip = _chip(w, ro_root.id)
    assert "RO" in chip.text()
    assert "READ-ONLY" in chip.toolTip()
    tip = w.lbl_root.toolTip()
    assert "READ-ONLY" in tip
    assert "read-only" in tip.lower()
    assert READ_ONLY_MSG_PREFIX in w.statusBar().currentMessage() or "read-only" in w.statusBar().currentMessage().lower()


READ_ONLY_MSG_PREFIX = "Cache root is on a read-only mount"


# --------------------------------------------------------------------------- #
# action gating across roots / RO / layouts
# --------------------------------------------------------------------------- #
def test_action_gating_across_roots_ro_and_layouts(make_window, tmp_path):
    scan, ro_root, ro_model, lm_root, lm_model = _ro_scan(tmp_path)
    w = make_window()
    w.apply_scan(scan)

    # RO root models: every destructive action stays disabled
    w.source_model.set_checked_keys([(ro_root.id, ro_model.repo_id)])
    assert not w.act_move_hot.isEnabled()
    assert not w.act_move_cold.isEnabled()
    assert not w.act_move_elsewhere.isEnabled()
    assert not w.act_delete.isEnabled()
    assert not w.act_redownload.isEnabled()

    # handlers explain why and start no worker
    dest = tmp_path / "dest"
    dest.mkdir()
    from hf_analyst.ui.dialogs import DeleteRequest, MoveRequest

    w._on_move(MoveRequest(models=[ro_model], dest_root=dest, style=MoveStyle.SYMLINK))
    assert not w.runner.busy
    assert "read-only" in w.statusBar().currentMessage().lower()
    w._on_delete(DeleteRequest(models=[ro_model], delete_targets=set(), confirmed=True))
    assert not w.runner.busy
    assert "read-only" in w.statusBar().currentMessage().lower()
    w._on_redownload()
    assert not w.runner.busy
    assert "only available for Hugging Face cache models" in w.statusBar().currentMessage()

    # writable folder-root model: move/delete enabled, redownload disabled (non-HF)
    w.source_model.set_checked_keys([(lm_root.id, lm_model.repo_id)])
    assert w.act_move_hot.isEnabled() and w.act_delete.isEnabled()
    assert not w.act_redownload.isEnabled()
    w._on_redownload()
    assert not w.runner.busy
    assert "Redownload is only available for Hugging Face cache models" in w.statusBar().currentMessage()

    # HF PARTIAL model on a writable root → redownload enabled
    wf_scan, hf_model = _writable_hf_partial_scan(tmp_path)
    w.apply_scan(wf_scan)
    w.source_model.set_checked([hf_model.repo_id])
    assert w.act_redownload.isEnabled()
    assert w.act_move_hot.isEnabled() and w.act_delete.isEnabled()


def _writable_hf_partial_scan(tmp_path):
    hub = tmp_path / "w_hub"
    hub.mkdir()
    root = ModelRoot(
        id="hf_cache:w", kind=RootKind.HF_CACHE, path=hub, label="HF",
        layout=LayoutKind.HF_HUB, exists=True, read_only=False, model_count=1,
    )
    model = ModelEntry(
        repo_id="acme/half", org="acme", name="half", path=hub / "models--acme--half",
        state=CacheState.PARTIAL, size_logical=GiB,
        root_id=root.id, root_kind=RootKind.HF_CACHE, layout=LayoutKind.HF_HUB,
    )
    return CacheScan(cache_root=hub, models=[model], roots=[root]), model


def test_delete_clicked_passes_scan_and_blocks_read_only(make_window, tmp_path, monkeypatch):
    scan, ro_root, ro_model, lm_root, lm_model = _ro_scan(tmp_path)
    w = make_window()
    w.apply_scan(scan)
    seen: list[object] = []

    class FakeDeleteDialog:
        def __init__(self, models, *, parent=None, scan=None):
            seen.append(scan)

        def exec(self):
            return int(QDialog.DialogCode.Rejected)

    monkeypatch.setattr(mw_module, "DeleteDialog", FakeDeleteDialog)

    # only read-only checked → status message, dialog never opens
    w.source_model.set_checked_keys([(ro_root.id, ro_model.repo_id)])
    w._on_delete_clicked()
    assert seen == []
    assert "read-only" in w.statusBar().currentMessage().lower()

    # writable model → dialog gets the scan (root labels in the list)
    w.source_model.set_checked_keys([(lm_root.id, lm_model.repo_id)])
    w._on_delete_clicked()
    assert seen == [w.scan]


# --------------------------------------------------------------------------- #
# per-root operation routing (real tmp fixtures)
# --------------------------------------------------------------------------- #
def test_move_groups_by_root_with_per_root_cache_root(make_window, ui_multi_scan,
                                                     classic_cache, lmstudio_models, tmp_path):
    app = QApplication.instance()
    from hf_analyst.ui.dialogs import MoveRequest

    scan, roots = ui_multi_scan
    w = make_window()
    w.apply_scan(scan)
    hf = next(m for m in scan.models if m.repo_id == "acme/tiny-bert")
    lm = next(m for m in scan.models if m.repo_id == "lmstudio-community/Qwen3-8B-GGUF")
    w.source_model.set_checked([hf.repo_id, lm.repo_id])
    checked = w.checked_models()
    assert {m.repo_id for m in checked} == {"acme/tiny-bert", "lmstudio-community/Qwen3-8B-GGUF"}
    rescans: list[int] = []
    w.start_scan = lambda: rescans.append(1)

    dest = tmp_path / "dest"
    dest.mkdir()
    w._on_move(MoveRequest(models=checked, dest_root=dest, style=MoveStyle.SYMLINK))
    assert _pump(app, lambda: not w.runner.busy)

    assert (classic_cache.root / "models--acme--tiny-bert").is_symlink()
    assert (dest / "acme" / "tiny-bert" / "blobs").is_dir()
    assert (lmstudio_models / "lmstudio-community" / "Qwen3-8B-GGUF").is_symlink()
    assert (dest / "lmstudio-community" / "Qwen3-8B-GGUF" / "Qwen3-8B-Q4_K_M.gguf").is_file()
    # siblings in both roots untouched
    assert not (classic_cache.root / "models--acme--tiny-gpt").is_symlink()
    assert not (lmstudio_models / "lmstudio-community" / "Half-GGUF").is_symlink()
    assert rescans == [1]
    assert w.statusBar().currentMessage().startswith("Moved 2 models, ")


def test_delete_groups_by_root_with_per_root_cache_root(make_window, ui_multi_scan,
                                                       classic_cache, lmstudio_models):
    app = QApplication.instance()
    from hf_analyst.ui.dialogs import DeleteRequest

    scan, roots = ui_multi_scan
    w = make_window()
    w.apply_scan(scan)
    hf = next(m for m in scan.models if m.repo_id == "acme/tiny-bert")
    lm = next(m for m in scan.models if m.repo_id == "lmstudio-community/Qwen3-8B-GGUF")
    rescans: list[int] = []
    w.start_scan = lambda: rescans.append(1)

    w._on_delete(DeleteRequest(models=[hf, lm], delete_targets=set(), confirmed=True))
    assert _pump(app, lambda: not w.runner.busy)

    assert not (classic_cache.root / "models--acme--tiny-bert").exists()
    assert (classic_cache.root / "models--acme--tiny-gpt").is_dir()
    assert not (lmstudio_models / "lmstudio-community" / "Qwen3-8B-GGUF").exists()
    assert (lmstudio_models / "lmstudio-community" / "Half-GGUF").is_dir()
    assert rescans == [1]
    assert w.statusBar().currentMessage().startswith("Deleted 2 models, ")


def test_delete_reports_read_only_models_never_silently_skips(make_window, tmp_path,
                                                               monkeypatch):
    app = QApplication.instance()
    from hf_analyst.ui.dialogs import DeleteRequest

    scan, ro_root, ro_model, lm_root, lm_model = _ro_scan(tmp_path)
    w = make_window()
    w.apply_scan(scan)
    captured: list[str] = []
    monkeypatch.setattr(w, "_show_error", captured.append)
    rescans: list[int] = []
    w.start_scan = lambda: rescans.append(1)

    w._on_delete(DeleteRequest(models=[ro_model, lm_model], delete_targets=set(),
                               confirmed=True))
    assert _pump(app, lambda: bool(captured) and not w.runner.busy)
    assert any("read-only" in c.lower() for c in captured)
    assert rescans == [1]


def test_redownload_groups_by_root_and_skips_non_hf(make_window, partial_cache, tmp_path,
                                                    monkeypatch):
    import hf_analyst.operations as op_module

    app = QApplication.instance()
    root2 = tmp_path / "ext_hub"
    root2.mkdir()
    m2 = build_model(root2, "beta", "half2", {"config.json": b"{}", "w.safetensors": b"w" * 20})
    inc = sha256_of(b"never-finished-2")
    (m2.path / "blobs" / f"{inc}.incomplete").write_bytes(b"partial")
    add_lock(root2, m2, f"{inc}.lock")

    lm = tmp_path / "lm"
    half = lm / "pub" / "half-lm"
    half.mkdir(parents=True)
    (half / "x.gguf").write_bytes(b"x" * 8)
    (half / "x.gguf.incomplete").write_bytes(b"inc")

    roots = [
        make_root(RootKind.HF_CACHE, partial_cache.root, source="test"),
        make_root(RootKind.HF_CACHE_EXTERNAL, root2, source="test"),
        make_root(RootKind.LMSTUDIO, lm, source="test"),
    ]
    scan = scan_roots(roots)
    by_repo = {m.repo_id: m for m in scan.models}
    hf1 = by_repo["acme/half-downloaded"]
    hf2 = by_repo["beta/half2"]
    lm_partial = by_repo["pub/half-lm"]
    assert hf1.state is CacheState.PARTIAL and hf2.state is CacheState.PARTIAL
    assert lm_partial.state is CacheState.PARTIAL

    calls: list[dict] = []

    def fake_snapshot_download(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        calls.append({"repo_id": repo_id, "cache_dir": cache_dir})
        for p in (Path(cache_dir) / f"models--{repo_id.replace('/', '--')}" / "blobs").glob("*.incomplete"):
            p.unlink()

    monkeypatch.setattr(op_module, "snapshot_download", fake_snapshot_download)

    w = make_window()
    w.apply_scan(scan)
    w.source_model.set_checked([hf1.repo_id, hf2.repo_id, lm_partial.repo_id])
    assert w.act_redownload.isEnabled()        # two eligible HF models
    rescans: list[int] = []
    w.start_scan = lambda: rescans.append(1)
    seen: list[list[str]] = []
    w.redownloadRequested.connect(lambda ids: seen.append(list(ids)))

    w._on_redownload()
    assert _pump(app, lambda: not w.runner.busy)
    assert seen == [["acme/half-downloaded", "beta/half2"]]
    assert calls == [
        {"repo_id": "acme/half-downloaded", "cache_dir": str(partial_cache.root)},
        {"repo_id": "beta/half2", "cache_dir": str(root2)},
    ]
    msg = w.statusBar().currentMessage()
    assert msg.startswith("Redownloaded 2 models, ")
    assert "1 skipped" in msg
    assert rescans == [1]


# --------------------------------------------------------------------------- #
# startup recovery sweep across HF roots × destination roots
# --------------------------------------------------------------------------- #
def test_startup_recovery_sweeps_every_hf_root(qapp, tmp_path, monkeypatch):
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        mw_module, "recover_journal",
        lambda root, dest: calls.append((str(root), str(dest))) or [],
    )
    hub = tmp_path / "hub"
    ext = tmp_path / "ext_hub"
    folder = tmp_path / "models"
    hot = tmp_path / "hot"
    for p in (hub, ext, folder, hot):
        p.mkdir()
    cfg = Config(cache_root_override=str(hub), hot_storage_path=str(hot), auto_roots=False)
    cfg.extra_roots = [
        {"kind": "hf_cache_external", "path": str(ext), "enabled": True},
        {"kind": "models_folder", "path": str(folder), "enabled": True},
    ]
    w = MainWindow(cfg, config_path=tmp_path / "config.json")
    try:
        roots_called = {r for r, _d in calls}
        assert str(hub) in roots_called
        assert str(ext) in roots_called
        assert str(folder) not in roots_called     # folder roots are never swept
        assert all(d == str(hot) for _r, d in calls)
    finally:
        w.close()

    # no destinations configured → sweep skipped entirely
    calls.clear()
    cfg2 = Config(cache_root_override=str(hub), auto_roots=False)
    w2 = MainWindow(cfg2, config_path=tmp_path / "config2.json")
    try:
        assert calls == []
    finally:
        w2.close()


# --------------------------------------------------------------------------- #
# empty state, legacy scans and the live cache smoke
# --------------------------------------------------------------------------- #
def test_empty_state_only_when_no_root_exists(make_window, tmp_path):
    w = make_window()
    missing = tmp_path / "nope"
    missing_root = ModelRoot(
        id="hf_cache:missing", kind=RootKind.HF_CACHE, path=missing, label="HF",
        layout=LayoutKind.HF_HUB, exists=False, model_count=0,
    )
    w.apply_scan(CacheScan(cache_root=missing, models=[], roots=[missing_root]))
    assert w.stack.currentWidget() is not w.tree
    text = w.empty_label.text()
    assert "+ Add tree" in text and "Settings" in text
    assert len(w.root_chips) == 1              # missing root chip still visible

    ok = tmp_path / "ok"
    ok.mkdir()
    ok_root = ModelRoot(
        id="models_folder:ok", kind=RootKind.MODELS_FOLDER, path=ok, label="OK",
        layout=LayoutKind.PUBLISHER_MODEL, exists=True, model_count=0,
    )
    w.apply_scan(CacheScan(cache_root=missing, models=[], roots=[missing_root, ok_root]))
    assert w.stack.currentWidget() is w.tree
    assert len(w.root_chips) == 2


def test_legacy_single_root_scan_chips_and_rows(make_window, classic_cache):
    scan = scan_cache(classic_cache.root)
    w = make_window()
    w.apply_scan(scan)
    assert len(w.root_chips) == 1
    chip = next(iter(w.root_chips.values()))
    assert chip.text() == "Hugging Face cache (2)"
    assert w._all_chip.isChecked()
    assert w.source_model.root_ids() == [scan.roots[0].id]
    assert w.stack.currentWidget() is w.tree

    # a roots-less legacy scan synthesises the "hf-main" root (ADL-52)
    legacy = CacheScan(cache_root=classic_cache.root, models=list(scan.models))
    w.apply_scan(legacy)
    assert list(w.root_chips) == ["hf-main"]
    assert w.root_chips["hf-main"].text() == "Hugging Face cache (2)"


@pytest.mark.realcache
def test_live_cache_readonly_smoke(qapp, real_cache, tmp_path):
    before = sorted(p.name for p in real_cache.iterdir())
    scan = scan_roots([make_root(RootKind.HF_CACHE, real_cache, source="test")])
    w = MainWindow(Config(), config_path=tmp_path / "config.json")
    try:
        w.apply_scan(scan)
        assert len(w.root_chips) == 1
        root = scan.roots[0]
        assert root.model_count == 4
        chip = w.root_chips[root.id]
        assert chip.text().startswith("Hugging Face cache (4)")
        assert w.lbl_root.text().startswith("1 tree · ")
        assert "Hugging Face cache" in w.lbl_root.toolTip()
        assert sorted(p.name for p in real_cache.iterdir()) == before
    finally:
        w.close()


# --------------------------------------------------------------------------- #
# SP-15 — run-only roots (CLI overrides) are scanned but never persisted
# --------------------------------------------------------------------------- #
def test_run_roots_override_discovery_and_are_not_persisted(qapp, tmp_path,
                                                            classic_cache,
                                                            lmstudio_models):
    from hf_analyst.models import RootKind
    from hf_analyst.roots import make_root

    roots = [
        make_root(RootKind.HF_CACHE, classic_cache.root, label="HF", source="cli",
                  user_defined=True),
        make_root(RootKind.LMSTUDIO, lmstudio_models, label="LM Studio", source="cli",
                  user_defined=True),
    ]
    cfg = Config()
    cfg_path = tmp_path / "config.json"
    w = MainWindow(cfg, config_path=cfg_path, run_roots=roots)
    try:
        scan = w._do_scan()
        assert [r.id for r in scan.roots] == [r.id for r in roots]
        assert {m.repo_id for m in scan.models} >= {
            "acme/tiny-bert", "acme/tiny-gpt", "lmstudio-community/Qwen3-8B-GGUF",
        }
        # the config object was never touched by the run-only roots
        assert cfg.extra_roots == [] and cfg.cache_root_override is None
        assert w.config.extra_roots == []
    finally:
        w.close()
    saved = json.loads(cfg_path.read_text())
    assert saved["extra_roots"] == []
    assert saved["cache_root_override"] is None
