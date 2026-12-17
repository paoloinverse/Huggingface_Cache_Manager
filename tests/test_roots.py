"""SP-11 — multi-root data model, config schema & cache-tree discovery.

Everything runs against synthetic homes under ``tmp_path``; the live-home test
is guarded by the ``realcache`` marker and only reads.  No Qt, no third-party
imports: the module under test is stdlib-only.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from hf_analyst import models as models_mod
from hf_analyst import roots as roots_mod
from hf_analyst.config import Config
from hf_analyst.models import (
    LayoutKind,
    ModelRoot,
    RootKind,
)
from hf_analyst.roots import (
    detect_layout,
    discover_roots,
    make_root,
    normalize_root_path,
    probe_studio_db,
    read_lmstudio_settings,
    root_id_for,
    validate_root,
    validate_roots,
)
from hf_analyst.scanner import MountInfo, MountTable

EMPTY_MOUNTS = MountTable()


def mkdirs(*paths: Path) -> Path:
    for p in paths:
        p.mkdir(parents=True, exist_ok=True)
    return paths[0]


def make_hub(root: Path, *model_dirs: str) -> Path:
    """Create an HF-hub-looking dir (``models--*`` subdirs)."""
    mkdirs(root)
    for name in model_dirs or ("models--acme--tiny",):
        mkdirs(root / name)
    return root


def by_kind(roots: list[ModelRoot], kind: RootKind) -> list[ModelRoot]:
    return [r for r in roots if r.kind is kind]


def by_source(roots: list[ModelRoot], source: str) -> list[ModelRoot]:
    return [r for r in roots if r.source == source]


# --------------------------------------------------------------------------- #
# req. 8 — root_id_for
# --------------------------------------------------------------------------- #
def test_root_id_for_formula_stability_and_kind_path_uniqueness(tmp_path):
    p = tmp_path / "hub"
    expected = f"hf_cache:{hashlib.sha1(os.path.normcase(str(p)).encode()).hexdigest()[:10]}"
    rid = root_id_for(RootKind.HF_CACHE, p)
    assert rid == expected
    assert root_id_for(RootKind.HF_CACHE, p) == rid          # stable across calls
    assert root_id_for("hf_cache", p) == rid                 # accepts the string kind
    assert root_id_for(RootKind.HF_CACHE, tmp_path / "other") != rid
    assert root_id_for(RootKind.LMSTUDIO, p) != rid


def test_root_id_for_relative_tilde_and_missing_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    abs_id = root_id_for(RootKind.MODELS_FOLDER, tmp_path / "rel" / "x")
    assert root_id_for(RootKind.MODELS_FOLDER, "rel/x") == abs_id
    assert root_id_for(RootKind.MODELS_FOLDER, "~/rel/x") == abs_id
    # missing paths work without raising
    assert root_id_for(RootKind.MODELS_FOLDER, tmp_path / "does" / "not" / "exist")


def test_root_id_for_does_not_resolve_symlinks(tmp_path):
    real = mkdirs(tmp_path / "real")
    link = tmp_path / "link"
    os.symlink(real, link)
    assert root_id_for(RootKind.HF_CACHE, link) != root_id_for(RootKind.HF_CACHE, real)


# --------------------------------------------------------------------------- #
# req. 9 — detect_layout
# --------------------------------------------------------------------------- #
def test_detect_layout_hf_hub_models_and_blobs(tmp_path):
    assert detect_layout(make_hub(tmp_path / "hub1")) is LayoutKind.HF_HUB
    blobs = mkdirs(tmp_path / "hub2" / "blobs")
    assert detect_layout(blobs.parent) is LayoutKind.HF_HUB


def test_detect_layout_unknown_for_folder_empty_missing_and_file(tmp_path):
    folder = mkdirs(tmp_path / "models" / "publisher" / "model")
    assert detect_layout(tmp_path / "models") is LayoutKind.UNKNOWN
    assert detect_layout(mkdirs(tmp_path / "empty")) is LayoutKind.UNKNOWN
    assert detect_layout(tmp_path / "missing") is LayoutKind.UNKNOWN
    a_file = tmp_path / "afile"
    a_file.write_text("x", encoding="utf-8")
    assert detect_layout(a_file) is LayoutKind.UNKNOWN
    assert detect_layout(folder) is LayoutKind.UNKNOWN


def test_detect_layout_max_entries_stops_early(tmp_path):
    hub = make_hub(tmp_path / "hub")
    assert detect_layout(hub, max_entries=1) is LayoutKind.HF_HUB
    assert detect_layout(hub, max_entries=0) is LayoutKind.UNKNOWN
    plain = mkdirs(tmp_path / "plain")
    for i in range(5):
        (plain / f"file{i}.txt").write_text("x", encoding="utf-8")
    assert detect_layout(plain, max_entries=3) is LayoutKind.UNKNOWN
    assert detect_layout(plain) is LayoutKind.UNKNOWN


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores permission bits")
def test_detect_layout_unreadable_is_unknown(tmp_path):
    d = mkdirs(tmp_path / "locked" / "models--x--y")
    os.chmod(d.parent, 0)
    try:
        assert detect_layout(d.parent) is LayoutKind.UNKNOWN
    finally:
        os.chmod(d.parent, 0o755)


# --------------------------------------------------------------------------- #
# req. 10 — normalize_root_path
# --------------------------------------------------------------------------- #
def test_normalize_root_path_hub_child_normalisation(tmp_path):
    hf = tmp_path / "hf"
    hub = make_hub(hf / "hub", "models--a--b")
    assert normalize_root_path(hf) == hub
    assert normalize_root_path(hub) == hub

    hf2 = tmp_path / "hf2"
    mkdirs(hf2 / "hub" / "blobs")
    assert normalize_root_path(hf2) == hf2 / "hub"

    # an empty hub/ dir is not enough to normalise
    hf3 = tmp_path / "hf3"
    mkdirs(hf3 / "hub")
    assert normalize_root_path(hf3) == hf3


def test_normalize_root_path_expands_tilde_absolutises_and_keeps_symlinks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert normalize_root_path("some/rel").is_absolute()
    assert normalize_root_path("some/rel") == tmp_path / "some" / "rel"
    assert normalize_root_path("~/hf") == tmp_path / "hf"
    # never resolves symlinks
    real_hub = make_hub(tmp_path / "realhub")
    link = tmp_path / "linkhub"
    os.symlink(real_hub, link)
    assert normalize_root_path(link) == link
    assert normalize_root_path(tmp_path / "missing") == tmp_path / "missing"


# --------------------------------------------------------------------------- #
# req. 11 — discover_roots: synthetic home matrix
# --------------------------------------------------------------------------- #
def build_synthetic_home(tmp_path: Path) -> dict[str, Path]:
    home = mkdirs(tmp_path / "home")
    paths = {
        "home": home,
        "hf": make_hub(home / ".cache" / "huggingface" / "hub"),
        "unsloth": mkdirs(home / ".unsloth" / "studio" / "models" / "pub" / "m1"),
        "lm_default": mkdirs(home / ".lmstudio" / "models" / "pub" / "m2"),
        "lm_custom": mkdirs(home / "custom-lm-models"),
        "lm_legacy": mkdirs(home / ".cache" / "lm-studio" / "models"),
        "lm_flatpak": mkdirs(
            home / ".var" / "app" / "ai.lmstudio.lm-studio" / ".lmstudio" / "models"
        ),
        "lm_hub_metadata": mkdirs(home / ".lmstudio" / "hub" / "models"),
    }
    settings = home / ".lmstudio" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    # LM Studio may write a UTF-8 BOM
    settings.write_text(
        "\ufeff" + json.dumps({"downloadsFolder": str(paths["lm_custom"])}),
        encoding="utf-8",
    )
    return paths


def test_discover_roots_synthetic_home_full_matrix(tmp_path):
    p = build_synthetic_home(tmp_path)
    home = p["home"]
    roots = discover_roots(Config(), env={}, home=home, mounts=EMPTY_MOUNTS)

    # primary HF first, always present
    assert roots[0].kind is RootKind.HF_CACHE
    assert roots[0].path == home / ".cache" / "huggingface" / "hub"
    assert roots[0].source == "default"
    assert roots[0].label == "Hugging Face cache"
    assert roots[0].layout is LayoutKind.HF_HUB
    assert roots[0].exists is True
    assert roots[0].display_name == "Hugging Face cache"

    # Unsloth default
    unsloth_default = [r for r in by_kind(roots, RootKind.UNSLOTH) if r.source == "default"]
    assert len(unsloth_default) == 1
    assert unsloth_default[0].path == home / ".unsloth" / "studio" / "models"
    assert unsloth_default[0].label == "Unsloth Studio models"
    assert unsloth_default[0].layout is LayoutKind.UNKNOWN
    assert unsloth_default[0].exists is True

    # LM Studio: settings (BOM!) + default + legacy + flatpak
    lm = by_kind(roots, RootKind.LMSTUDIO)
    lm_by_source = {r.source: r for r in lm}
    assert set(lm_by_source) == {"lmstudio:settings", "default", "legacy", "flatpak"}
    assert lm_by_source["lmstudio:settings"].path == p["lm_custom"]
    assert lm_by_source["default"].path == home / ".lmstudio" / "models"
    assert lm_by_source["legacy"].path == home / ".cache" / "lm-studio" / "models"
    assert lm_by_source["flatpak"].path == (
        home / ".var" / "app" / "ai.lmstudio.lm-studio" / ".lmstudio" / "models"
    )
    assert all(r.label == "LM Studio models" for r in lm)
    assert all(r.display_name == "LM Studio models" for r in lm)
    assert all(r.layout is LayoutKind.UNKNOWN for r in lm)

    # virtual metadata dir is never auto-scanned
    assert all(r.path != p["lm_hub_metadata"] for r in roots)

    # deterministic ordering: primary → unsloth → lmstudio
    kinds = [r.kind for r in roots]
    assert kinds.index(RootKind.UNSLOTH) > 0
    assert max(i for i, k in enumerate(kinds) if k is RootKind.UNSLOTH) < min(
        i for i, k in enumerate(kinds) if k is RootKind.LMSTUDIO
    )

    # no duplicates, unique ids, no warnings/problems for healthy roots
    assert len({r.id for r in roots}) == len(roots)
    assert len({r.path for r in roots}) == len(roots)
    assert all(r.warnings == [] for r in roots)
    assert all(r.problems == [] for r in roots)


def test_discover_roots_lmstudio_corrupt_settings_and_bad_values_tolerated(tmp_path):
    home = mkdirs(tmp_path / "home")
    lm = mkdirs(home / ".lmstudio" / "models")
    settings = home / ".lmstudio" / "settings.json"

    settings.write_text("{corrupt json!!", encoding="utf-8")
    roots = discover_roots(Config(), env={}, home=home, mounts=EMPTY_MOUNTS)
    assert any(r.path == lm and r.source == "default" for r in roots)

    settings.write_text(json.dumps({"downloadsFolder": 42}), encoding="utf-8")
    assert read_lmstudio_settings(home) is None
    settings.write_text(json.dumps({"downloadsFolder": "relative/path"}), encoding="utf-8")
    assert read_lmstudio_settings(home) is None
    settings.write_text(json.dumps({"other": "/x"}), encoding="utf-8")
    assert read_lmstudio_settings(home) is None
    # no exception ever escapes discovery on corrupt settings
    discover_roots(Config(), env={}, home=home, mounts=EMPTY_MOUNTS)


@pytest.mark.parametrize(
    "env_var,rel_models",
    [
        ("UNSLOTH_STUDIO_HOME", ("models",)),
        ("STUDIO_HOME", ("models",)),
        ("UNSLOTH_HOME", ("studio", "models")),
    ],
)
def test_discover_roots_studio_env_overrides(tmp_path, env_var, rel_models):
    home = mkdirs(tmp_path / "home")
    # default must NOT be used when env is set
    mkdirs(home / ".unsloth" / "studio" / "models")
    env_root = mkdirs(tmp_path / "studio-env")
    expected_models = env_root.joinpath(*rel_models)
    mkdirs(expected_models)

    roots = discover_roots(
        Config(), env={env_var: str(env_root)}, home=home, mounts=EMPTY_MOUNTS
    )
    unsloth = by_kind(roots, RootKind.UNSLOTH)
    models_roots = [r for r in unsloth if r.path == expected_models]
    assert len(models_roots) == 1
    assert models_roots[0].source == f"env:{env_var}"
    assert models_roots[0].label == "Unsloth Studio models"
    # default root is replaced, not added
    assert all(r.path != home / ".unsloth" / "studio" / "models" for r in unsloth)


def test_discover_roots_studio_cache_and_db_probe(tmp_path):
    home = mkdirs(tmp_path / "home")
    studio = home / ".unsloth" / "studio"
    mkdirs(studio / "models")
    cache_hub = make_hub(studio / "cache" / "huggingface" / "hub")
    db_cache_home = tmp_path / "db-cache-home"
    make_hub(db_cache_home / "hub")
    model_dir = mkdirs(tmp_path / "extra-model-dir")
    other_dir = mkdirs(tmp_path / "not-a-model-dir")
    missing_dir = tmp_path / "missing-model-dir"

    con = sqlite3.connect(studio / "studio.db")
    con.execute("CREATE TABLE app_settings (key TEXT, value TEXT)")
    con.executemany(
        "INSERT INTO app_settings VALUES (?, ?)",
        [
            ("hugging_face_cache_home", str(db_cache_home)),
            ("custom_model_folders", json.dumps([str(model_dir), str(missing_dir)])),
            ("unrelated_dir", str(other_dir)),
        ],
    )
    con.commit()
    con.close()

    roots = discover_roots(Config(), env={}, home=home, mounts=EMPTY_MOUNTS)
    unsloth = by_kind(roots, RootKind.UNSLOTH)

    cache_root = [r for r in unsloth if r.source == "studio:cache"]
    assert len(cache_root) == 1
    assert cache_root[0].path == cache_hub
    assert cache_root[0].layout is LayoutKind.HF_HUB
    assert cache_root[0].label == "Unsloth Studio HF cache"

    db_roots = [r for r in unsloth if r.source == "studio:db"]
    assert any(r.path == db_cache_home / "hub" and r.layout is LayoutKind.HF_HUB for r in db_roots)
    assert any(r.path == model_dir and r.layout is LayoutKind.UNKNOWN for r in db_roots)
    assert all(r.path != other_dir for r in roots)       # key has no "model"
    assert all(r.path != missing_dir for r in roots)     # must exist


def test_probe_studio_db_corrupt_empty_and_no_table_tolerated(tmp_path):
    studio = mkdirs(tmp_path / "studio")
    db = studio / "studio.db"

    assert probe_studio_db(studio) == []  # no db at all

    db.write_bytes(b"this is not sqlite")
    assert probe_studio_db(studio) == []

    db.unlink()
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE something_else (a TEXT)")
    con.commit()
    con.close()
    assert probe_studio_db(studio) == []

    con = sqlite3.connect(db)
    con.execute("DROP TABLE something_else")
    con.execute("CREATE TABLE app_settings (name TEXT, value TEXT)")
    con.execute("INSERT INTO app_settings VALUES ('custom_model_path', '/tmp/x')")
    con.commit()
    con.close()
    assert probe_studio_db(studio) == [("custom_model_path", "/tmp/x")]


def test_probe_studio_db_retries_with_immutable_on_lock(tmp_path, monkeypatch):
    studio = mkdirs(tmp_path / "studio")
    db = studio / "studio.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE app_settings (key TEXT, value TEXT)")
    con.execute("INSERT INTO app_settings VALUES ('hugging_face_cache_home', '/x')")
    con.commit()
    con.close()

    calls: list[str] = []
    real = roots_mod._query_app_settings

    def fake(db_path, uri_suffix):
        calls.append(uri_suffix)
        if "immutable" not in uri_suffix:
            raise sqlite3.OperationalError("database is locked")
        return real(db_path, uri_suffix)

    monkeypatch.setattr(roots_mod, "_query_app_settings", fake)
    assert probe_studio_db(studio) == [("hugging_face_cache_home", "/x")]
    assert calls == ["mode=ro", "mode=ro&immutable=1"]


def test_discover_roots_corrupt_studio_db_tolerated(tmp_path):
    home = mkdirs(tmp_path / "home")
    studio = mkdirs(home / ".unsloth" / "studio")
    (studio / "studio.db").write_bytes(b"garbage")
    roots = discover_roots(Config(), env={}, home=home, mounts=EMPTY_MOUNTS)
    assert all(r.source != "studio:db" for r in roots)


# --------------------------------------------------------------------------- #
# overrides win over env/defaults; missing overrides are shown
# --------------------------------------------------------------------------- #
def test_discover_roots_overrides_win_and_missing_override_has_problem(tmp_path):
    home = mkdirs(tmp_path / "home")
    mkdirs(home / ".unsloth" / "studio" / "models")
    mkdirs(home / ".lmstudio" / "models")
    studio_env = mkdirs(tmp_path / "studio-env")
    mkdirs(studio_env / "models")

    missing_unsloth = tmp_path / "missing-unsloth-models"
    missing_lm = tmp_path / "missing-lm-models"
    cfg = Config(
        unsloth_models_path=str(missing_unsloth),
        lmstudio_models_path=str(missing_lm),
    )
    roots = discover_roots(
        cfg, env={"UNSLOTH_STUDIO_HOME": str(studio_env)}, home=home, mounts=EMPTY_MOUNTS
    )

    unsloth = by_kind(roots, RootKind.UNSLOTH)
    assert [r.source for r in unsloth] == ["override:unsloth_models_path"]
    assert unsloth[0].path == missing_unsloth
    assert unsloth[0].user_defined is True
    assert unsloth[0].exists is False
    assert any("path does not exist" in p for p in unsloth[0].problems)

    lm = by_kind(roots, RootKind.LMSTUDIO)
    assert [r.source for r in lm] == ["override:lmstudio_models_path"]
    assert lm[0].path == missing_lm
    assert lm[0].user_defined is True
    assert lm[0].exists is False
    assert any("path does not exist" in p for p in lm[0].problems)


def test_discover_roots_primary_env_and_config_override(tmp_path):
    home = mkdirs(tmp_path / "home")
    env_hub = tmp_path / "env-hub"
    roots = discover_roots(Config(), env={"HF_HUB_CACHE": str(env_hub)}, home=home, mounts=EMPTY_MOUNTS)
    assert roots[0].path == env_hub
    assert roots[0].source == "env:HF_HUB_CACHE"

    override = tmp_path / "override-hub"
    cfg = Config(cache_root_override=str(override))
    roots = discover_roots(cfg, env={"HF_HUB_CACHE": str(env_hub)}, home=home, mounts=EMPTY_MOUNTS)
    assert roots[0].path == override
    assert roots[0].source == "config_override"

    # tilde override expands against the home seam
    cfg = Config(cache_root_override="~/tilde-hub")
    roots = discover_roots(cfg, env={}, home=home, mounts=EMPTY_MOUNTS)
    assert roots[0].path == home / "tilde-hub"


# --------------------------------------------------------------------------- #
# extra_roots
# --------------------------------------------------------------------------- #
def test_discover_roots_extra_roots_normalised_ordered_and_typed(tmp_path):
    home = mkdirs(tmp_path / "home")
    ext_hf = tmp_path / "ext" / "huggingface"
    make_hub(ext_hf / "hub")
    models_folder = mkdirs(tmp_path / "models" / "pub" / "m")
    real_hub_folder = make_hub(tmp_path / "hub-folder")
    missing_ext = tmp_path / "missing-ext"

    cfg = Config(extra_roots=[
        {"kind": "hf_cache_external", "path": str(ext_hf), "label": "Ext hub"},
        {"kind": "models_folder", "path": str(models_folder), "enabled": False},
        {"kind": "models_folder", "path": str(real_hub_folder)},
        {"kind": "hf_cache_external", "path": str(missing_ext)},
    ])
    roots = discover_roots(cfg, env={}, home=home, mounts=EMPTY_MOUNTS)
    extras = [r for r in roots if r.source == "user"]
    assert [r.path for r in extras] == [
        ext_hf / "hub",
        models_folder,
        real_hub_folder,
        missing_ext,
    ]
    assert [r.kind for r in extras] == [
        RootKind.HF_CACHE_EXTERNAL,
        RootKind.MODELS_FOLDER,
        RootKind.MODELS_FOLDER,
        RootKind.HF_CACHE_EXTERNAL,
    ]
    assert extras[0].display_name == "Ext hub"
    assert extras[0].layout is LayoutKind.HF_HUB
    assert extras[0].user_defined is True and extras[0].enabled is True
    assert extras[1].enabled is False
    assert extras[1].layout is LayoutKind.UNKNOWN
    assert extras[2].layout is LayoutKind.HF_HUB          # real hub keeps HF layout
    assert extras[3].layout is LayoutKind.HF_HUB          # hf_cache_external forced
    assert extras[3].exists is False
    assert any("path does not exist" in p for p in extras[3].problems)
    # extra roots come after auto roots
    assert roots.index(extras[0]) > 0
    assert all(roots.index(r) > 0 for r in extras)


def test_discover_roots_extra_roots_invalid_entries_skipped(tmp_path):
    home = mkdirs(tmp_path / "home")
    good = mkdirs(tmp_path / "good")
    cfg = Config()
    cfg.extra_roots = [
        {"kind": "hf_cache", "path": str(good)},        # primary not addable
        {"kind": "bogus", "path": str(good)},
        {"kind": "models_folder", "path": ""},
        "not-a-dict",
        {"kind": "models_folder", "path": str(good)},   # the only valid one
    ]
    roots = discover_roots(cfg, env={}, home=home, mounts=EMPTY_MOUNTS)
    extras = [r for r in roots if r.source == "user"]
    assert [r.path for r in extras] == [good]


def test_discover_roots_auto_roots_false_and_disabled_root_ids(tmp_path):
    p = build_synthetic_home(tmp_path)
    home = p["home"]

    all_roots = discover_roots(Config(), env={}, home=home, mounts=EMPTY_MOUNTS)
    assert any(r.kind is RootKind.UNSLOTH for r in all_roots)
    assert any(r.kind is RootKind.LMSTUDIO for r in all_roots)

    extra = {"kind": "models_folder", "path": str(p["lm_custom"])}
    override = tmp_path / "override-unsloth"
    mkdirs(override)
    cfg = Config(
        auto_roots=False,
        unsloth_models_path=str(override),
        extra_roots=[extra],
    )
    roots = discover_roots(cfg, env={}, home=home, mounts=EMPTY_MOUNTS)
    assert [r.kind for r in roots] == [RootKind.HF_CACHE, RootKind.UNSLOTH, RootKind.MODELS_FOLDER]
    assert roots[1].source == "override:unsloth_models_path"
    assert roots[2].source == "user"
    assert all(r.source not in ("lmstudio:settings", "default", "legacy", "flatpak") for r in roots[1:])

    # disabled_root_ids marks matching roots enabled=False but keeps them
    target = next(r for r in all_roots if r.source == "lmstudio:settings")
    cfg2 = Config(disabled_root_ids=[target.id])
    roots2 = discover_roots(cfg2, env={}, home=home, mounts=EMPTY_MOUNTS)
    found = next(r for r in roots2 if r.id == target.id)
    assert found.enabled is False
    assert all(r.enabled for r in roots2 if r.id != target.id)


# --------------------------------------------------------------------------- #
# dedupe / nested
# --------------------------------------------------------------------------- #
def test_discover_roots_dedupe_first_wins_with_warning(tmp_path):
    home = mkdirs(tmp_path / "home")
    lm_default = mkdirs(home / ".lmstudio" / "models")
    # user adds the same path again as a models_folder extra root
    cfg = Config(extra_roots=[{"kind": "models_folder", "path": str(lm_default)}])
    roots = discover_roots(cfg, env={}, home=home, mounts=EMPTY_MOUNTS)

    matching = [r for r in roots if r.path == lm_default]
    assert len(matching) == 1
    kept = matching[0]
    assert kept.kind is RootKind.LMSTUDIO
    assert kept.source == "default"
    assert any("also detected as models_folder (user)" in w for w in kept.warnings)


def test_discover_roots_dedupe_by_realpath_and_symlink(tmp_path):
    home = mkdirs(tmp_path / "home")
    real = mkdirs(tmp_path / "real-models")
    link = tmp_path / "link-models"
    os.symlink(real, link)
    cfg = Config(extra_roots=[
        {"kind": "models_folder", "path": str(real)},
        {"kind": "models_folder", "path": str(link)},
    ])
    roots = discover_roots(cfg, env={}, home=home, mounts=EMPTY_MOUNTS)
    extras = [r for r in roots if r.source == "user"]
    assert len(extras) == 1
    assert extras[0].path == real
    assert any("also detected as models_folder (user)" in w for w in extras[0].warnings)


def test_discover_roots_nested_roots_flagged_on_both(tmp_path):
    home = mkdirs(tmp_path / "home")
    outer = mkdirs(tmp_path / "outer")
    inner = mkdirs(outer / "inner")
    cfg = Config(extra_roots=[
        {"kind": "models_folder", "path": str(outer)},
        {"kind": "models_folder", "path": str(inner)},
    ])
    roots = discover_roots(cfg, env={}, home=home, mounts=EMPTY_MOUNTS)
    r_outer = next(r for r in roots if r.path == outer)
    r_inner = next(r for r in roots if r.path == inner)
    assert any("nested inside" in w for w in r_inner.warnings)
    assert any("nested inside" in w for w in r_outer.warnings)
    assert r_outer in roots and r_inner in roots  # kept, only flagged


# --------------------------------------------------------------------------- #
# empty state, home failure, make_root, validate_*
# --------------------------------------------------------------------------- #
def test_discover_roots_primary_always_present_when_missing(tmp_path):
    home = mkdirs(tmp_path / "empty-home")
    roots = discover_roots(Config(), env={}, home=home, mounts=EMPTY_MOUNTS)
    assert len(roots) == 1
    primary = roots[0]
    assert primary.kind is RootKind.HF_CACHE
    assert primary.path == home / ".cache" / "huggingface" / "hub"
    assert primary.exists is False
    assert primary.layout is LayoutKind.HF_HUB
    assert any("path does not exist" in p for p in primary.problems)


def test_discover_roots_home_failure_is_guarded(tmp_path, monkeypatch):
    def boom(cls=None):
        raise RuntimeError("no home")

    monkeypatch.setattr(Path, "home", boom)
    roots = discover_roots(Config(), env={}, mounts=EMPTY_MOUNTS)
    assert roots and roots[0].kind is RootKind.HF_CACHE
    assert any("home directory" in w for w in roots[0].warnings)


def test_make_root_mount_readonly_and_problem_cases(tmp_path):
    d = mkdirs(tmp_path / "root")
    ro_mount = MountInfo(device="/dev/ro0", mountpoint=tmp_path, fstype="ext4",
                         options=("ro",), read_only=True)
    table = MountTable(entries=[ro_mount])
    root = make_root(
        RootKind.MODELS_FOLDER, d, label="L", source="unit", enabled=False,
        user_defined=True, mounts=table,
    )
    assert root.id == root_id_for(RootKind.MODELS_FOLDER, d)
    assert (root.label, root.source, root.enabled, root.user_defined) == ("L", "unit", False, True)
    assert root.exists is True and root.real_path == d.resolve()
    assert root.read_only is True
    assert root.mount is not None and root.mount.fstype == "ext4"
    assert root.layout is LayoutKind.UNKNOWN and root.problems == []

    plain = make_root(RootKind.MODELS_FOLDER, d)
    assert plain.mount is None and plain.read_only is False

    missing = make_root(RootKind.MODELS_FOLDER, tmp_path / "nope")
    assert missing.exists is False
    assert missing.real_path == tmp_path / "nope"
    assert missing.problems == ["path does not exist"]

    a_file = tmp_path / "afile"
    a_file.write_text("x", encoding="utf-8")
    file_root = make_root(RootKind.MODELS_FOLDER, a_file)
    assert file_root.exists is True
    assert "path is not a directory" in file_root.problems

    none_root = make_root(RootKind.MODELS_FOLDER, None)
    assert none_root.id == "" and none_root.path is None
    assert none_root.problems == ["path is not set"]


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores permission bits")
def test_validate_root_missing_file_unreadable_and_ok(tmp_path):
    good = mkdirs(tmp_path / "good")
    assert validate_root(ModelRoot(id="a", kind=RootKind.MODELS_FOLDER, path=good)) == []

    missing = ModelRoot(id="b", kind=RootKind.MODELS_FOLDER, path=tmp_path / "missing")
    assert any("does not exist" in i for i in validate_root(missing))

    a_file = tmp_path / "afile"
    a_file.write_text("x", encoding="utf-8")
    file_root = ModelRoot(id="c", kind=RootKind.MODELS_FOLDER, path=a_file)
    assert any("not a directory" in i for i in validate_root(file_root))

    locked = mkdirs(tmp_path / "locked")
    os.chmod(locked, 0)
    try:
        ro = ModelRoot(id="d", kind=RootKind.MODELS_FOLDER, path=locked)
        assert any("not readable" in i for i in validate_root(ro))
    finally:
        os.chmod(locked, 0o755)

    no_path = ModelRoot(id="e", kind=RootKind.MODELS_FOLDER, path=None)
    assert validate_root(no_path) == ["Models folder: no path configured"]


def test_validate_roots_reports_duplicates_and_nesting(tmp_path):
    outer = mkdirs(tmp_path / "outer")
    inner = mkdirs(outer / "inner")
    missing = tmp_path / "missing"

    r1 = ModelRoot(id="dup", kind=RootKind.MODELS_FOLDER, path=outer)
    r2 = ModelRoot(id="dup", kind=RootKind.MODELS_FOLDER, path=outer)       # dup id + path
    r3 = ModelRoot(id="r3", kind=RootKind.MODELS_FOLDER, path=inner)        # nested
    r4 = ModelRoot(id="r4", kind=RootKind.MODELS_FOLDER, path=missing)      # missing
    issues = validate_roots([r1, r2, r3, r4])
    joined = "\n".join(issues)
    assert "duplicate root id: dup" in joined
    assert "duplicate root path" in joined
    assert "nested inside" in joined
    assert "does not exist" in joined

    # healthy list → no issues
    assert validate_roots([
        ModelRoot(id="ok1", kind=RootKind.MODELS_FOLDER, path=outer),
    ]) == []


def test_roots_module_reexports_models_helpers():
    assert roots_mod.root_for_model is models_mod.root_for_model
    assert roots_mod.models_in_root is models_mod.models_in_root
    assert roots_mod.group_models_by_root is models_mod.group_models_by_root
    assert roots_mod.ModelRoot is models_mod.ModelRoot
    assert roots_mod.RootKind is models_mod.RootKind
    assert roots_mod.LayoutKind is models_mod.LayoutKind


# --------------------------------------------------------------------------- #
# live home (read-only)
# --------------------------------------------------------------------------- #
@pytest.mark.realcache
def test_live_discover_roots_default_rule_and_performance():
    start = time.perf_counter()
    roots = discover_roots(Config(), env={})
    elapsed = time.perf_counter() - start
    assert roots
    primary = roots[0]
    assert primary.kind is RootKind.HF_CACHE
    assert primary.path == Path.home() / ".cache" / "huggingface" / "hub"
    assert primary.source == "default"
    assert primary.layout is LayoutKind.HF_HUB
    assert elapsed < 0.05, f"discover_roots took {elapsed * 1000:.1f} ms"


@pytest.mark.realcache
def test_live_discover_roots_with_real_env_and_stable_ids():
    first = discover_roots(Config())
    second = discover_roots(Config())
    assert first and first[0].kind is RootKind.HF_CACHE
    assert first[0].layout is LayoutKind.HF_HUB
    assert [r.id for r in first] == [r.id for r in second]
    # no exceptions and unique ids on the real machine
    assert len({r.id for r in first}) == len(first)


# --------------------------------------------------------------------------- #
# SP-15 — add_user_roots (CLI --root specs)
# --------------------------------------------------------------------------- #
def test_add_user_roots_normalises_dedupes_and_tags_source(tmp_path):
    from hf_analyst.roots import add_user_roots

    hf_dir = make_hub(tmp_path / "huggingface" / "hub")
    folder = tmpdirs = tmp_path / "models"
    tmpdirs.mkdir()
    roots = [make_root(RootKind.HF_CACHE, tmp_path / "hub", label="HF", source="default")]

    out = add_user_roots(
        roots,
        [("models_folder", str(folder)), ("hf_cache_external", str(hf_dir.parent))],
        source="cli",
    )
    assert out is roots
    assert [r.kind for r in roots] == [
        RootKind.HF_CACHE, RootKind.MODELS_FOLDER, RootKind.HF_CACHE_EXTERNAL,
    ]
    folder_root, hf_ext = roots[1], roots[2]
    assert folder_root.source == "cli" and folder_root.user_defined is True
    # .../huggingface normalises to .../huggingface/hub for an HF-kind root
    assert Path(hf_ext.path) == hf_dir
    assert hf_ext.layout is LayoutKind.HF_HUB

    # a spec duplicating an existing root's path is skipped; kept root notes it
    again = add_user_roots(roots, [("models_folder", str(folder))], source="cli")
    assert again is roots and len(roots) == 3
    assert any("also detected as models_folder (cli)" in w for w in folder_root.warnings)


def test_add_user_roots_nested_annotation_and_bad_specs(tmp_path):
    from hf_analyst.roots import add_user_roots

    outer = tmp_path / "outer"
    (outer / "inner").mkdir(parents=True)
    roots = [make_root(RootKind.MODELS_FOLDER, outer, label="Outer", source="user")]
    add_user_roots(
        roots,
        [("models_folder", str(outer / "inner")), ("not-a-kind", "/x"), ("models_folder", "")],
        source="cli",
    )
    assert len(roots) == 2
    assert any("nested inside" in w for w in roots[1].warnings)
    assert any("has a root nested inside it" in w for w in roots[0].warnings)
