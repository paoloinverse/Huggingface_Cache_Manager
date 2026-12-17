"""Unit tests for hf_analyst.config (SP-01). Uses tmp_path only; never the live FS."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from hf_analyst.config import Config, ConfigWriteError, config_dir, config_path
from hf_analyst.models import MoveStyle, StorageTier


# --------------------------------------------------------------------------- #
# locations
# --------------------------------------------------------------------------- #
def test_xdg_override_via_env(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert config_dir() == tmp_path / "xdg" / "hf-cache-analyst"
    assert config_path() == tmp_path / "xdg" / "hf-cache-analyst" / "config.json"


def test_relative_xdg_config_home_is_ignored(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/thing")
    assert config_dir().parent.name == ".config"  # fell back to ~/.config


def test_default_location_under_home(monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    d = config_dir()
    assert d == Path.home() / ".config" / "hf-cache-analyst"


# --------------------------------------------------------------------------- #
# defaults & serialization
# --------------------------------------------------------------------------- #
def test_defaults():
    cfg = Config()
    assert cfg.version == 1
    assert cfg.default_move_style is MoveStyle.SYMLINK
    assert cfg.cache_root_override is None
    assert cfg.column_widths == []
    # SP-11 multi-root defaults
    assert cfg.unsloth_models_path is None
    assert cfg.lmstudio_models_path is None
    assert cfg.extra_roots == []
    assert cfg.auto_roots is True
    assert cfg.disabled_root_ids == []
    d = cfg.to_dict()
    expected_keys = {
        "version", "cache_root_override", "hot_storage_path", "cold_storage_path",
        "last_custom_move_dir", "default_move_style", "window_geometry", "window_state",
        "column_widths", "window_splitter_sizes",
        "unsloth_models_path", "lmstudio_models_path", "extra_roots",
        "auto_roots", "disabled_root_ids",
    }
    assert set(d) == expected_keys  # exact JSON schema, no extras
    assert d["default_move_style"] == "symlink"


def test_round_trip_from_dict_to_dict_equals():
    cfg = Config()
    assert Config.from_dict(cfg.to_dict()) == cfg

    populated = Config(
        cache_root_override="/data/hub-cache",
        hot_storage_path="/fast/nvme",
        cold_storage_path="/slow/hdd/cold",
        last_custom_move_dir="/mnt/usb",
        default_move_style=MoveStyle.PRUNE,
        window_geometry="base64blob==",
        window_state="stateblob==",
        column_widths=[280, 110, 130],
        window_splitter_sizes=[400, 200],
    )
    assert Config.from_dict(populated.to_dict()) == populated


def test_missing_keys_use_defaults_and_partial_json_is_ok():
    cfg = Config.from_dict({"hot_storage_path": "/cold"})
    assert cfg.hot_storage_path == "/cold"
    assert cfg.default_move_style is MoveStyle.SYMLINK
    assert cfg.load_warnings == []


def test_unknown_key_preserved_in_extra_and_resaved():
    cfg = Config.from_dict({"future_feature": {"a": 1}, "hot_storage_path": "/x"})
    assert cfg.extra["future_feature"] == {"a": 1}
    d = cfg.to_dict()
    assert d["future_feature"] == {"a": 1}          # merged back at top level
    assert Config.from_dict(d).extra["future_feature"] == {"a": 1}


@pytest.mark.parametrize("bad_key,bad_value", [
    ("version", "one"),                                   # wrong type -> default
    ("hot_storage_path", 42),                             # not str/null
    ("default_move_style", "turbo"),                      # invalid enum member
    ("column_widths", "wide,please"),                     # not a list
    ("window_splitter_sizes", [100, "x"]),                # entry dropped + warning
])
def test_wrong_types_fall_back_to_default_with_warning(bad_key, bad_value):
    cfg = Config.from_dict({bad_key: bad_value})
    assert cfg.load_warnings and any(bad_key in w for w in cfg.load_warnings)


def test_column_widths_non_int_entries_dropped():
    cfg = Config.from_dict({"column_widths": [100, 2.5, "x", 300]})
    assert cfg.column_widths == [100, 300]
    assert len(cfg.load_warnings) == 2


# --------------------------------------------------------------------------- #
# load / corrupt file handling
# --------------------------------------------------------------------------- #
def test_load_missing_file_returns_defaults(tmp_path):
    cfg = Config.load(tmp_path / "config.json")
    assert cfg == Config()
    assert cfg.load_warnings == []


def test_corrupt_file_is_backed_up_and_defaults_returned(tmp_path):
    p = tmp_path / "config.json"
    p.write_text("{not valid json!!!", encoding="utf-8")
    cfg = Config.load(p)
    assert cfg == Config()
    assert cfg.load_warnings and "not valid JSON" in cfg.load_warnings[0]
    backups = list(tmp_path.glob("config.json.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{not valid json!!!"
    assert not p.exists()


def test_load_non_object_json_is_backed_up(tmp_path):
    p = tmp_path / "config.json"
    p.write_text("[1, 2, 3]", encoding="utf-8")
    cfg = Config.load(p)
    assert cfg == Config()
    assert list(tmp_path.glob("config.json.bak-*"))


def test_load_valid_file(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"hot_storage_path": "/fast", "default_move_style": "prune"}), encoding="utf-8")
    cfg = Config.load(p)
    assert cfg.hot_storage_path == "/fast"
    assert cfg.default_move_style is MoveStyle.PRUNE


# --------------------------------------------------------------------------- #
# save (atomic, permissions, errors)
# --------------------------------------------------------------------------- #
def test_save_creates_dir_0700_and_leaves_no_tmp(tmp_path):
    target = tmp_path / "nested" / "deeper" / "config.json"
    cfg = Config(hot_storage_path="/cold")
    cfg.save(target)

    mode = stat.S_IMODE(target.parent.stat().st_mode)
    assert mode == 0o700
    leftovers = [q.name for q in target.parent.iterdir() if q.suffix == ".tmp"]
    assert leftovers == []
    reloaded = Config.load(target)
    assert reloaded == cfg


def test_save_is_atomic_previous_content_survives_failure(tmp_path, monkeypatch):
    p = tmp_path / "config.json"
    p.write_text('{"version": 1}', encoding="utf-8")

    real_replace = os.replace

    def boom(src, dst):
        raise OSError("read-only filesystem")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(ConfigWriteError):
        Config().save(p)
    monkeypatch.setattr(os, "replace", real_replace)

    # original file untouched, no tmp leftover
    assert p.read_text(encoding="utf-8") == '{"version": 1}'
    assert not (tmp_path / "config.json.tmp").exists()


def test_config_write_error_is_oserror():
    assert issubclass(ConfigWriteError, OSError)


# --------------------------------------------------------------------------- #
# validate()
# --------------------------------------------------------------------------- #
def test_validate_clean_and_unset_override(tmp_path):
    cfg = Config()
    issues = cfg.validate()
    assert len(issues) == 1 and "cache root override" in issues[0]

    hot = tmp_path / "hot"; cold = tmp_path / "cold"
    hot.mkdir(); cold.mkdir()
    cfg.cache_root_override = str(hot)
    cfg.hot_storage_path = str(hot)
    cfg.cold_storage_path = str(cold)
    assert cfg.validate() == []


def test_validate_hot_equals_cold(tmp_path):
    d = tmp_path / "same"; d.mkdir()
    cfg = Config(cache_root_override=str(d), hot_storage_path=str(d), cold_storage_path=str(d))
    assert any("identical" in i for i in cfg.validate())


@pytest.mark.parametrize("inner_name", ["hot", "cold"])
def test_validate_nested_paths(tmp_path, inner_name):
    outer = tmp_path / "outer"; outer.mkdir()
    inner = outer / inner_name; inner.mkdir()
    hot, cold = (str(inner), str(outer)) if inner_name == "hot" else (str(outer), str(inner))
    cfg = Config(cache_root_override=str(outer), hot_storage_path=hot, cold_storage_path=cold)
    assert any("inside" in i for i in cfg.validate())


def test_validate_missing_and_non_directory(tmp_path):
    a_file = tmp_path / "afile"; a_file.write_text("x", encoding="utf-8")
    cfg = Config(
        cache_root_override=str(tmp_path / "nope"),
        hot_storage_path=str(a_file),      # exists but not a directory
        cold_storage_path=str(tmp_path / "missing"),  # does not exist
    )
    issues = cfg.validate()
    assert any("not a directory" in i for i in issues)
    assert any("does not exist" in i and "cold" in i for i in issues)


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores permission bits")
def test_validate_not_writable(tmp_path):
    ro = tmp_path / "ro"; ro.mkdir()
    os.chmod(ro, stat.S_IRUSR | stat.S_IXUSR)  # r-x only
    try:
        cfg = Config(cache_root_override=str(ro), hot_storage_path=str(ro))
        assert any("not writable" in i for i in cfg.validate())
    finally:
        os.chmod(ro, 0o755)


# --------------------------------------------------------------------------- #
# tier_for()
# --------------------------------------------------------------------------- #
def _tiers(tmp_path):
    hot = tmp_path / "hot"; cold = tmp_path / "cold"
    other = tmp_path / "other"
    for d in (hot, cold, other):
        d.mkdir()
    cfg = Config(hot_storage_path=str(hot), cold_storage_path=str(cold))
    return cfg, hot, cold, other


def test_tier_for_plain_directories(tmp_path):
    cfg, hot, cold, other = _tiers(tmp_path)
    (hot / "models--a--b").mkdir()
    assert cfg.tier_for(hot / "models--a--b") is StorageTier.HOT
    assert cfg.tier_for(cold) is StorageTier.COLD
    assert cfg.tier_for(other / "stuff.txt") is StorageTier.OTHER
    assert cfg.tier_for("/definitely/elsewhere") is StorageTier.OTHER


def test_tier_for_symlinked_model_dir_points_into_cold(tmp_path):
    """Move & Symlink case: cache-root entry is a symlink; target lives in Cold."""
    cfg, hot, cold, other = _tiers(tmp_path)
    real_model = cold / "unsloth--m"
    real_model.mkdir()
    link = other / "hub" / "models--unsloth--m"   # cache root sits under "other"
    link.parent.mkdir(parents=True)
    os.symlink(str(real_model), link)

    assert cfg.tier_for(link) is StorageTier.COLD  # resolved target wins


def test_tier_for_link_inside_hot_pointing_elsewhere(tmp_path):
    """The link's own location counts: inside Hot, target elsewhere -> HOT."""
    cfg, hot, cold, other = _tiers(tmp_path)
    outside = tmp_path / "outside"; outside.mkdir()
    link = hot / "payload.bin"
    os.symlink(str(outside / "payload.bin"), link)

    assert cfg.tier_for(link) is StorageTier.HOT


def test_tier_for_tilde_and_relative_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "hotdir").mkdir()
    cfg = Config(hot_storage_path="~/hotdir")
    assert cfg.tier_for("hotdir/sub/dir") is StorageTier.HOT  # relative to CWD
    assert cfg.tier_for(Path("hotdir")) is StorageTier.HOT


# --------------------------------------------------------------------------- #
# import / export
# --------------------------------------------------------------------------- #
def test_export_is_pretty_sorted_and_does_not_touch_live_file(tmp_path):
    live = tmp_path / "config.json"
    cfg = Config(hot_storage_path="/cold", cache_root_override="/hub")
    cfg.save(live)

    out = tmp_path / "exported.json"
    cfg.export_json(out)
    text = out.read_text(encoding="utf-8")
    assert '\n  "' in text                       # indent=2
    keys = [k for k in json.loads(text)]
    assert keys == sorted(keys)                   # sort_keys=True

    live_before = live.read_text(encoding="utf-8")
    cfg.cold_storage_path = "/mutated-in-memory"  # must NOT hit the live file
    assert live.read_text(encoding="utf-8") == live_before


def test_import_json_replaces_in_place_and_returns_warnings(tmp_path):
    src = tmp_path / "someone-elses.json"
    src.write_text(json.dumps({
        "hot_storage_path": "/imported-hot",
        "default_move_style": "prune",
        "mystery_key": 7,
    }), encoding="utf-8")

    cfg = Config(hot_storage_path="/old", cold_storage_path=str(tmp_path))
    warnings = cfg.import_json(src)

    assert cfg.hot_storage_path == "/imported-hot"
    assert cfg.default_move_style is MoveStyle.PRUNE
    assert cfg.extra["mystery_key"] == 7
    # validate() results are included (paths like /imported-hot do not exist here)
    assert any("does not exist" in w for w in warnings)


def test_import_json_invalid_raises_without_touching_config(tmp_path):
    bad = tmp_path / "bad.json"; bad.write_text("{oops", encoding="utf-8")
    cfg = Config(hot_storage_path="/keep-me")
    with pytest.raises(ValueError):
        cfg.import_json(bad)
    assert cfg.hot_storage_path == "/keep-me"


def test_reset_restores_defaults(tmp_path):
    cfg = Config(hot_storage_path="/x", column_widths=[1, 2])
    cfg.extra["junk"] = True
    cfg.reset()
    assert cfg == Config()
    assert cfg.extra == {} and cfg.load_warnings == []


# --------------------------------------------------------------------------- #
# SP-11 — multi-root config schema
# --------------------------------------------------------------------------- #
def test_sp11_new_fields_round_trip():
    cfg = Config(
        unsloth_models_path="/data/unsloth-models",
        lmstudio_models_path="/data/lmstudio-models",
        extra_roots=[
            {"kind": "hf_cache_external", "path": "/mnt/other/hub", "label": "Other hub", "enabled": True},
            {"kind": "models_folder", "path": "/data/models"},
        ],
        auto_roots=False,
        disabled_root_ids=["lmstudio:0123456789"],
    )
    restored = Config.from_dict(cfg.to_dict())
    assert restored == cfg
    assert restored.extra_roots == cfg.extra_roots
    assert restored.auto_roots is False
    assert restored.disabled_root_ids == ["lmstudio:0123456789"]
    assert restored.load_warnings == []


def test_sp11_old_config_json_loads_with_defaults():
    old = {
        "version": 1,
        "cache_root_override": None,
        "hot_storage_path": "/fast",
        "default_move_style": "prune",
    }
    cfg = Config.from_dict(old)
    assert cfg.hot_storage_path == "/fast"
    assert cfg.unsloth_models_path is None
    assert cfg.lmstudio_models_path is None
    assert cfg.extra_roots == []
    assert cfg.auto_roots is True
    assert cfg.disabled_root_ids == []
    assert cfg.load_warnings == []


def test_sp11_extra_roots_invalid_entries_dropped_with_warnings():
    cfg = Config.from_dict({
        "extra_roots": [
            {"kind": "models_folder", "path": "/ok"},          # valid
            {"kind": "hf_cache", "path": "/nope"},             # primary kind not addable
            {"kind": "bogus", "path": "/nope"},                # bad kind
            {"kind": "models_folder", "path": ""},             # empty path
            {"kind": "models_folder"},                          # missing path
            "not-a-dict",                                        # non-dict
            {"kind": "lmstudio", "path": "/x", "label": 42, "enabled": "yes"},  # bad optionals
        ]
    })
    assert cfg.extra_roots == [
        {"kind": "models_folder", "path": "/ok"},
        {"kind": "lmstudio", "path": "/x"},
    ]
    assert len(cfg.load_warnings) >= 6
    # still round-trips cleanly
    assert Config.from_dict(cfg.to_dict()) == cfg


def test_sp11_wrong_types_for_new_fields_fall_back_with_warnings():
    cfg = Config.from_dict({
        "auto_roots": "yes",
        "extra_roots": "not-a-list",
        "disabled_root_ids": "nope",
        "unsloth_models_path": 42,
        "lmstudio_models_path": ["/x"],
    })
    assert cfg.auto_roots is True
    assert cfg.extra_roots == []
    assert cfg.disabled_root_ids == []
    assert cfg.unsloth_models_path is None
    assert cfg.lmstudio_models_path is None
    for key in ("auto_roots", "extra_roots", "disabled_root_ids",
                "unsloth_models_path", "lmstudio_models_path"):
        assert any(key in w for w in cfg.load_warnings), key


def test_sp11_disabled_root_ids_non_strings_dropped():
    cfg = Config.from_dict({"disabled_root_ids": ["ok:1", 7, None, ""]})
    assert cfg.disabled_root_ids == ["ok:1", ""]
    assert len(cfg.load_warnings) == 2


def test_sp11_validate_reports_new_root_problems(tmp_path):
    a_file = tmp_path / "afile"
    a_file.write_text("x", encoding="utf-8")
    outer = tmp_path / "outer"
    inner = outer / "inner"
    inner.mkdir(parents=True)
    cfg = Config(
        cache_root_override=str(tmp_path),
        unsloth_models_path=str(tmp_path / "missing-unsloth"),
        lmstudio_models_path=str(a_file),
        extra_roots=[
            {"kind": "models_folder", "path": str(outer)},   # nested with inner
            {"kind": "models_folder", "path": str(inner)},
            {"kind": "models_folder", "path": str(tmp_path)},  # duplicate of cache override
            {"kind": "bogus", "path": str(tmp_path)},          # invalid kind
            {"kind": "models_folder", "path": ""},            # missing path
        ],
    )
    issues = cfg.validate()
    joined = "\n".join(issues)
    assert "unsloth models path" in joined and "does not exist" in joined
    assert "lmstudio models path" in joined and "not a directory" in joined
    assert "invalid kind" in joined
    assert "missing path" in joined
    assert "duplicate root path" in joined
    assert "nested" in joined


def test_sp11_validate_disabled_ids_and_clean_config(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    d = tmp_path / "models"
    d.mkdir()
    cfg = Config(
        cache_root_override=str(cache),
        extra_roots=[{"kind": "models_folder", "path": str(d)}],
    )
    assert cfg.validate() == []
    cfg.disabled_root_ids = ["ok", 5]  # type: ignore[list-item]
    assert any("disabled root ids" in i for i in cfg.validate())
    cfg.disabled_root_ids = []
    cfg.extra_roots = ["bad"]  # type: ignore[list-item]
    assert any("extra roots" in i for i in cfg.validate())


def test_sp11_export_import_round_trips_extra_roots(tmp_path):
    cfg = Config(
        unsloth_models_path=str(tmp_path / "unsloth"),
        lmstudio_models_path=str(tmp_path / "lm"),
        extra_roots=[{"kind": "hf_cache_external", "path": str(tmp_path / "ext"), "label": "Ext"}],
        auto_roots=False,
        disabled_root_ids=["models_folder:deadbeef00"],
    )
    out = tmp_path / "exported.json"
    cfg.export_json(out)
    target = Config()
    warnings = target.import_json(out)
    assert target.extra_roots == cfg.extra_roots
    assert target.unsloth_models_path == cfg.unsloth_models_path
    assert target.lmstudio_models_path == cfg.lmstudio_models_path
    assert target.auto_roots is False
    assert target.disabled_root_ids == cfg.disabled_root_ids
    assert warnings  # validate() reports the missing directories
