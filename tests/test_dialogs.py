"""SP-06 acceptance tests — dialogs (run offscreen; req. 15: pure builders, no exec()).

Covers the subplan test plan: settings validation labels + save round-trip,
move-dialog OK gating without free space (``shutil.disk_usage`` monkeypatched),
delete-dialog step gating (checkbox + typed ``DELETE``) and the external-symlink
choice defaulting to *Unlink only* — plus the problems/about dialogs.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QLabel, QListWidget, QRadioButton

from hf_analyst import __version__
from hf_analyst.config import Config
from hf_analyst.models import CacheState, ModelEntry, MoveStyle
from hf_analyst.ui import dialogs
from hf_analyst.ui.dialogs import (
    AboutDialog,
    DeleteDialog,
    MoveDialog,
    MoveRequest,
    ProblemsDialog,
    SettingsDialog,
    gib_str,
)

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
def dirs(tmp_path):
    hot, cold, other = (tmp_path / n for n in ("hot", "cold", "other"))
    for d in (hot, cold, other):
        d.mkdir()
    return SimpleNamespace(hot=hot, cold=cold, other=other, root=tmp_path)


@pytest.fixture
def roomy_space(monkeypatch):
    """Patch shutil.disk_usage inside the dialogs module: 500 GiB free."""
    monkeypatch.setattr(
        dialogs.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=1024 * GiB, used=524 * GiB, free=500 * GiB),
    )


# --------------------------------------------------------------------------- #
# SettingsDialog (req. 11)
# --------------------------------------------------------------------------- #
def test_settings_populates_from_config(qapp, dirs):
    cfg = Config(cache_root_override=str(dirs.root), hot_storage_path=str(dirs.hot))
    dlg = SettingsDialog(cfg)
    assert dlg.edit_cache_root.text() == str(dirs.root)
    assert dlg.edit_hot.text() == str(dirs.hot)
    assert dlg.edit_cold.text() == ""


def test_settings_validation_is_live_and_amber(qapp, dirs):
    dlg = SettingsDialog(Config())
    # amber styling per req. 11
    assert "#F39C12" in dlg.validation_label.styleSheet()
    dlg.edit_hot.setText(str(dirs.root / "missing-dir"))
    issues = dlg.validation_issues()
    assert any("path does not exist" in i for i in issues)
    # the label updates live through textChanged — no manual refresh needed
    assert "does not exist" in dlg.validation_label.text()


def test_settings_readonly_note_present(qapp):
    dlg = SettingsDialog(Config())
    labels = [lbl.text().lower() for lbl in dlg.findChildren(QLabel)]
    assert any("read-only" in t and ("move" in t or "delete" in t) for t in labels)


def test_settings_ok_saves_roundtrip(qapp, dirs):
    """Acceptance: hot/cold paths round-trip through config.save()."""
    cfg_path = dirs.root / "config.json"
    cfg = Config()
    dlg = SettingsDialog(cfg, save_path=cfg_path)
    dlg.edit_cache_root.setText(str(dirs.root))
    dlg.edit_hot.setText(str(dirs.hot))
    dlg.edit_cold.setText(str(dirs.cold))
    dlg.ok_button.click()  # → _on_ok: apply_to_config + save + accept

    assert cfg_path.exists()
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert data["hot_storage_path"] == str(dirs.hot)
    assert data["cold_storage_path"] == str(dirs.cold)
    assert data["cache_root_override"] == str(dirs.root)

    reloaded = Config.load(cfg_path)
    assert reloaded.hot_storage_path == str(dirs.hot)
    assert reloaded.cold_storage_path == str(dirs.cold)
    # the in-memory config was applied too (no save side effect on it)
    assert cfg.hot_storage_path == str(dirs.hot)


def test_settings_cancel_saves_nothing(qapp, dirs):
    cfg_path = dirs.root / "config.json"
    cfg = Config()
    dlg = SettingsDialog(cfg, save_path=cfg_path)
    dlg.edit_hot.setText(str(dirs.hot))
    dlg.cancel_button.click()  # rejected → reject, no _on_ok, no save
    assert not cfg_path.exists()
    assert cfg.hot_storage_path is None


def test_settings_save_error_keeps_dialog_open(qapp, dirs, monkeypatch):
    def raiser(*_a, **_k):
        raise OSError("disk full")

    cfg = Config()
    monkeypatch.setattr(cfg, "save", raiser)
    shown: list[str] = []
    accepted: list[int] = []
    dlg = SettingsDialog(cfg, save_path=dirs.root / "config.json")
    monkeypatch.setattr(dlg, "_show_error", shown.append, raising=False)
    monkeypatch.setattr(dlg, "accept", lambda: accepted.append(1), raising=False)

    dlg.edit_hot.setText(str(dirs.hot))
    dlg.ok_button.click()

    assert shown and "disk full" in shown[0]
    assert accepted == []  # dialog stays open so nothing is lost


# --------------------------------------------------------------------------- #
# MoveDialog (req. 12)
# --------------------------------------------------------------------------- #
def test_move_dialog_defaults_and_summary(qapp, dirs, roomy_space):
    cfg = Config(hot_storage_path=str(dirs.hot))
    models = [make_model("acme/a", logical=2 * GiB), make_model("acme/b", logical=1 * GiB)]
    dlg = MoveDialog(models, cfg, preset="hot")
    assert dlg.rb_hot.isChecked()

    total = 3 * GiB
    expected = (
        f"2 models, {gib_str(total)} to copy, "
        f"free space on destination: {gib_str(500 * GiB)}"
    )
    assert dlg.summary_label.text() == expected
    assert dlg.ok_button.isEnabled()

    req = dlg.build_request()
    assert isinstance(req, MoveRequest)
    assert [m.repo_id for m in req.models] == ["acme/a", "acme/b"]
    assert req.dest_root == dirs.hot
    assert req.style == MoveStyle.SYMLINK  # config default


def test_move_dialog_ok_disabled_without_space(qapp, dirs, monkeypatch):
    cfg = Config(hot_storage_path=str(dirs.hot))
    models = [make_model("acme/big", logical=10 * GiB)]

    def usage(_p):  # only 5 GiB free vs a 10.5 GiB requirement
        return SimpleNamespace(total=100 * GiB, used=95 * GiB, free=5 * GiB)

    monkeypatch.setattr(dialogs.shutil, "disk_usage", usage)
    dlg = MoveDialog(models, cfg, preset="hot")
    assert not dlg.ok_button.isEnabled()
    assert "not enough" in dlg.summary_label.text()

    # plenty of space → enabled again (same dialog, re-evaluated)
    monkeypatch.setattr(
        dialogs.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=100 * GiB, used=0, free=50 * GiB),
    )
    dlg._refresh()
    assert dlg.ok_button.isEnabled()


def test_move_dialog_elsewhere_validation(qapp, dirs, roomy_space):
    models = [make_model("acme/x", logical=GiB)]
    dlg = MoveDialog(models, Config(), preset="elsewhere")
    assert dlg.rb_elsewhere.isChecked()
    assert not dlg.ok_button.isEnabled()  # no path chosen yet

    dlg.edit_elsewhere.setText(str(dirs.root / "nope"))
    assert not dlg.ok_button.isEnabled()  # does not exist
    assert "does not exist" in dlg.summary_label.text()

    dlg.edit_elsewhere.setText(str(dirs.other))
    assert dlg.ok_button.isEnabled()
    assert dlg.build_request().dest_root == dirs.other


def test_move_dialog_style_default_from_config(qapp, dirs, roomy_space):
    cfg = Config(hot_storage_path=str(dirs.hot), default_move_style=MoveStyle.PRUNE)
    dlg = MoveDialog([make_model("acme/a")], cfg)
    assert dlg.rb_style_prune.isChecked()  # radio style defaults from config
    assert dlg.build_request().style == MoveStyle.PRUNE

    dlg.rb_style_symlink.setChecked(True)
    assert dlg.build_request().style == MoveStyle.SYMLINK


def test_move_dialog_hot_unconfigured_message(qapp):
    dlg = MoveDialog([make_model("acme/a")], Config(), preset="hot")
    assert not dlg.ok_button.isEnabled()
    assert "not configured" in dlg.summary_label.text()


# --------------------------------------------------------------------------- #
# DeleteDialog (req. 13) — two steps, deletes NOTHING itself
# --------------------------------------------------------------------------- #
def test_delete_dialog_review_page(qapp, dirs):
    m1 = make_model("acme/normal", logical=2 * GiB, shared=GiB)   # exclusive: 1 GiB
    ext = make_model(
        "acme/linked", external=True, logical=GiB,
    )
    ext.path = dirs.root / "models--acme--linked"
    ext.real_path = dirs.other

    dlg = DeleteDialog([m1, ext])
    assert dlg.current_page == 0
    listed = [dlg.list_models.item(r).text() for r in range(dlg.list_models.count())]
    assert listed == ["acme/normal", "acme/linked"]
    # total reclaimable = sum of size_exclusive (shared blobs excluded)
    reclaim_text = dlg.reclaim_label.text()
    assert "Reclaimable now" in reclaim_text
    assert gib_str(2 * GiB) in reclaim_text

    # per-external-symlink choice exists and defaults to Unlink only
    radios = {rb.text(): rb for rb in dlg.findChildren(QRadioButton)}
    assert "Unlink only" in radios and "Unlink + delete target data" in radios
    assert radios["Unlink only"].isChecked()
    assert not radios["Unlink + delete target data"].isChecked()

    # shared-blob refcount note is displayed
    labels = [lbl.text().lower() for lbl in dlg.findChildren(QLabel)]
    assert any("refcount" in t or "shared blobs" in t for t in labels)


def test_delete_dialog_step_gating(qapp):
    dlg = DeleteDialog([make_model("acme/a")])
    assert dlg.btn_continue.isEnabled()

    dlg.btn_continue.click()
    assert dlg.current_page == 1
    assert not dlg.btn_delete.isEnabled()  # nothing confirmed yet

    dlg.edit_confirm.setText("delete")     # wrong case
    assert not dlg.btn_delete.isEnabled()
    dlg.edit_confirm.setText("DELETE")     # right word, box unchecked
    assert not dlg.btn_delete.isEnabled()

    dlg.check_understand.setChecked(True)  # both gates → enabled
    assert dlg.btn_delete.isEnabled()

    req = dlg.build_request()
    assert req.confirmed is True
    assert [m.repo_id for m in req.models] == ["acme/a"]

    dlg.check_understand.setChecked(False)
    assert not dlg.btn_delete.isEnabled()
    assert dlg.build_request().confirmed is False


def test_delete_dialog_targets_and_deletes_nothing(qapp, tmp_path):
    real = tmp_path / "external-data"
    real.mkdir()
    payload = real / "weights.bin"
    payload.write_bytes(b"x" * 1024)

    ext = make_model("acme/linked", external=True, logical=GiB)
    ext.path = tmp_path / "models--acme--linked"
    ext.real_path = real
    plain = make_model("acme/plain")

    dlg = DeleteDialog([plain, ext])
    radios = {rb.text(): rb for rb in dlg.findChildren(QRadioButton)}

    assert dlg.build_request().delete_targets == set()  # default: unlink only
    radios["Unlink + delete target data"].click()
    assert dlg.build_request().delete_targets == {"acme/linked"}

    # complete step 2 and press Delete — the dialog must accept, never delete
    dlg.btn_continue.click()
    dlg.check_understand.setChecked(True)
    dlg.edit_confirm.setText("DELETE")
    dlg.btn_delete.click()  # → _finish → accept; no filesystem side effects

    assert payload.exists() and payload.read_bytes() == b"x" * 1024
    req = dlg.build_request()
    assert req.confirmed is True
    assert req.delete_targets == {"acme/linked"}


# --------------------------------------------------------------------------- #
# ProblemsDialog (req. 14) & AboutDialog
# --------------------------------------------------------------------------- #
def test_problems_dialog_rows(qapp):
    entries = [
        make_model("acme/a", problems=["broken symlink: x", "incomplete download: y"]),
        make_model("acme/b"),
    ]
    dlg = ProblemsDialog(entries)
    assert dlg.table is not None and dlg.table.rowCount() == 2
    cells = {dlg.table.item(r, 0).text(): dlg.table.item(r, 1).text() for r in range(2)}
    assert cells["acme/a"] in ("broken symlink: x", "incomplete download: y")
    all_text = {dlg.table.item(r, 1).text() for r in range(dlg.table.rowCount())}
    assert {"broken symlink: x", "incomplete download: y"} <= all_text


def test_problems_dialog_empty(qapp):
    dlg = ProblemsDialog([make_model("acme/ok")])
    assert dlg.table is None
    labels = [lbl.text() for lbl in dlg.findChildren(QLabel)]
    assert any("No problems" in t for t in labels)


def test_about_dialog(qapp):
    dlg = AboutDialog()
    body = dlg.label_body.text()
    assert "HF Cache Analyst" in body
    assert __version__ in body
