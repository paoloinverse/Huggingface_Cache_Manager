"""SP-02 — cache-root discovery, probe_cache_root and cross-device checks.

Synthetic caches from conftest + explicit empty/synthetic MountTables keep every
test deterministic; the live-cache tests are guarded by the ``realcache`` marker.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from hf_analyst.config import Config
from hf_analyst.scanner import (
    CacheRootInfo,
    MountInfo,
    MountTable,
    discover_cache_root,
    is_cross_device,
    probe_cache_root,
    read_mounts,
)

EMPTY = MountTable()  # no mounts known at all → deterministic synthetic behaviour


def table_of(*infos: MountInfo) -> MountTable:
    return MountTable(entries=list(infos))


def mi(device: str, mp: str, fstype: str = "ext4", ro: bool = False) -> MountInfo:
    opts = ("ro", "noatime") if ro else ("rw", "relatime")
    return MountInfo(device=device, mountpoint=Path(mp), fstype=fstype,
                     options=opts, read_only=ro)


# --------------------------------------------------------------------------- #
# req. 5 — discover_cache_root precedence
# --------------------------------------------------------------------------- #
def test_default_rule_when_nothing_set():
    path, rule = discover_cache_root(config=None, env={})
    assert rule == "default"
    assert path == Path.home() / ".cache" / "huggingface" / "hub"


@pytest.mark.parametrize(
    "env,expected_rule,tail",
    [
        ({"HF_HUB_CACHE": "/hc"}, "env:HF_HUB_CACHE", ("hc",)),
        ({"HF_HOME": "/hh"}, "env:HF_HOME", ("hh", "hub")),
        ({"HUGGINGFACE_HUB_CACHE": "/legacy"}, "env:HUGGINGFACE_HUB_CACHE", ("legacy",)),
        ({"XDG_CACHE_HOME": "/xdg"}, "env:XDG_CACHE_HOME", ("xdg", "huggingface", "hub")),
    ],
)
def test_each_rule_alone(tmp_path, env, expected_rule, tail):
    path, rule = discover_cache_root(config=None, env=env)
    assert rule == expected_rule
    assert path == Path("/").joinpath(*tail)


def test_full_stack_precedence():
    env_all = {
        "HF_HUB_CACHE": "/one",
        "HF_HOME": "/two",
        "HUGGINGFACE_HUB_CACHE": "/three",
        "XDG_CACHE_HOME": "/four",
    }
    assert discover_cache_root(env=dict(env_all))[1] == "env:HF_HUB_CACHE"
    del env_all["HF_HUB_CACHE"]
    assert discover_cache_root(env=dict(env_all))[1] == "env:HF_HOME"
    del env_all["HF_HOME"]
    assert discover_cache_root(env=dict(env_all))[1] == "env:HUGGINGFACE_HUB_CACHE"


def test_config_override_beats_env(tmp_path):
    cfg = Config(cache_root_override=str(tmp_path / "ovr"))
    path, rule = discover_cache_root(config=cfg, env={"HF_HUB_CACHE": "/hc"})
    assert rule == "config_override"
    assert path == tmp_path / "ovr"


def test_config_none_or_empty_falls_through():
    cfg_none = Config()  # cache_root_override=None
    assert discover_cache_root(config=cfg_none, env={"HF_HOME": "/hh"})[1] == "env:HF_HOME"
    cfg_empty = Config(cache_root_override="")  # empty string counts as unset
    assert discover_cache_root(config=cfg_empty, env={"XDG_CACHE_HOME": "/xdg"})[1] == "env:XDG_CACHE_HOME"


@pytest.mark.parametrize("var", ["HF_HUB_CACHE", "HF_HOME", "HUGGINGFACE_HUB_CACHE", "XDG_CACHE_HOME"])
def test_empty_string_env_counts_as_unset(var):
    # every var alone set to "" → falls all the way through to the default rule
    assert discover_cache_root(env={var: ""})[1] == "default"
    # and an empty higher-priority var does not block lower ones
    env = {"HF_HUB_CACHE": "", "HF_HOME": "/hh"}
    path, rule = discover_cache_root(env=env)
    assert (rule, path) == ("env:HF_HOME", Path("/hh") / "hub")


def test_relative_and_tilde_values_are_absolutised(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path, _ = discover_cache_root(env={"HF_HUB_CACHE": "rel/cache"})
    assert path == tmp_path / "rel" / "cache"
    assert path.is_absolute()

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    path, _ = discover_cache_root(config=Config(cache_root_override="~/hubx"), env={})
    assert path == home / "hubx"
    path, _ = discover_cache_root(env={"HF_HUB_CACHE": "~/envhub"})
    assert path == home / "envhub"


def test_discovery_does_not_require_existence(tmp_path):
    missing = tmp_path / "definitely" / "not" / "there"
    path, rule = discover_cache_root(config=Config(cache_root_override=str(missing)), env={})
    assert (rule, path) == ("config_override", missing)


# --------------------------------------------------------------------------- #
# req. 6 — probe_cache_root (synthetic)
# --------------------------------------------------------------------------- #
def test_probe_missing_root_never_raises(tmp_path):
    missing = tmp_path / "nope"
    info = probe_cache_root(missing, EMPTY)
    assert isinstance(info, CacheRootInfo)
    assert info.exists is False
    assert info.model_count == 0
    assert len(info.problems) == 1
    assert info.problems[0].startswith("cache root does not exist")
    assert info.real_path == Path(os.path.abspath(missing))


def test_probe_plain_cache_with_empty_table(classic_cache):
    info = probe_cache_root(classic_cache.root, EMPTY)
    assert info.exists is True
    assert info.is_symlink is False
    assert info.model_count == 2
    assert info.symlinked_models == []
    assert info.bind_mounted_models == []
    assert info.readonly_models == []
    assert info.read_only is False
    assert info.mount is None      # empty table knows nothing
    assert info.problems == []
    assert info.real_path == classic_cache.root.resolve()


def test_probe_with_synthetic_mounts_ro_and_rw(classic_cache):
    rw = probe_cache_root(classic_cache.root, table_of(mi("/dev/nvme0n1p1", "/")))
    assert rw.read_only is False
    assert rw.readonly_models == []
    assert rw.mount is not None and rw.mount.fstype == "ext4"

    ro = probe_cache_root(classic_cache.root, table_of(mi("/dev/ro0", "/", ro=True)))
    assert ro.read_only is True
    # every model dir sits under the ro mount → all flagged, no destructive actions allowed
    assert sorted(ro.readonly_models) == ["models--acme--tiny-bert", "models--acme--tiny-gpt"]


def test_probe_symlinked_model_dir_outside_root(external_model_cache):
    info = probe_cache_root(external_model_cache.root, EMPTY)
    assert info.model_count == 1
    # root is tmp/external/hub; the real model dir lives at tmp/external/cold/models--...
    expected_target = external_model_cache.root.parent / "cold" / "models--acme--moved-model"
    assert info.symlinked_models == [("models--acme--moved-model", expected_target.resolve())]
    assert info.problems == []


def test_probe_bind_mounted_model_dir(monkeypatch, classic_cache):
    target = str(classic_cache.root / "models--acme--tiny-bert")
    monkeypatch.setattr("os.path.ismount", lambda p: str(p) == target)
    info = probe_cache_root(classic_cache.root, EMPTY)
    assert info.bind_mounted_models == ["models--acme--tiny-bert"]

    # If the cache root itself is a mountpoint, an ismount model dir is normal, not bind.
    monkeypatch.setattr("os.path.ismount", lambda p: True)
    info2 = probe_cache_root(classic_cache.root, EMPTY)
    assert info2.bind_mounted_models == []


def test_probe_is_symlink_root(external_model_cache, tmp_path):
    # A cache root that is itself a symlink to the real hub dir.
    real_hub = tmp_path / "realhub"
    real_hub.mkdir()
    link = tmp_path / "linkhub"
    os.symlink(real_hub, link)
    info = probe_cache_root(link, EMPTY)
    assert info.exists is True
    assert info.is_symlink is True
    assert info.real_path == real_hub.resolve()
    assert info.model_count == 0
    assert info.problems == []


# --------------------------------------------------------------------------- #
# req. 4 — is_cross_device
# --------------------------------------------------------------------------- #
def test_is_cross_device_same_dir_is_false(tmp_path):
    tmp_path.mkdir(exist_ok=True)
    assert is_cross_device(tmp_path, tmp_path) is False


def test_is_cross_device_missing_paths_never_raise():
    bogus = Path("/definitely-gone-xyz/a"), Path("/definitely-gone-xyz/b")
    assert is_cross_device(*bogus) is False            # no table, stat fails → False
    table = table_of(mi("devX", "/definitely-gone-xyz"))  # both under one device → False
    assert is_cross_device(bogus[0], bogus[1], mounts=table) is False


def test_is_cross_device_fallback_compares_mount_devices(tmp_path, monkeypatch):
    real_stat = os.stat

    def fake_stat(p, *args, **kwargs):
        if "gone" in str(p):
            raise FileNotFoundError(2, "No such file or directory", str(p))
        return real_stat(p, *args, **kwargs)

    monkeypatch.setattr(os, "stat", fake_stat)  # object form: string form misfires here
    a, b = "/gone-a/file", "/gone-b/file"   # both missing → stat branch fails
    diff_devs = table_of(mi("devA", "/gone-a"), mi("devB", "/gone-b"))
    assert is_cross_device(a, b, mounts=diff_devs) is True
    same_devs = table_of(mi("sameDev", "/gone-a"), mi("sameDev", "/gone-b"))
    assert is_cross_device(a, b, mounts=same_devs) is False
    unknown = table_of(mi("devA", "/elsewhere"))     # only one side known → False
    assert is_cross_device(a, b, mounts=unknown) is False


# --------------------------------------------------------------------------- #
# live-cache acceptance (read-only; skipped when the cache is absent)
# --------------------------------------------------------------------------- #
@pytest.mark.realcache
def test_live_proc_mounts_parse_cleanly():
    table = read_mounts()
    assert len(table) > 10
    assert table.warnings == []          # acceptance: no warnings on this machine
    assert any(i.fstype == "ext4" for i in table)


@pytest.mark.realcache
def test_live_discovery_rules():
    path, rule = discover_cache_root(config=Config(), env={})
    assert (rule, path) == ("default", Path.home() / ".cache" / "huggingface" / "hub")

    path2, rule2 = discover_cache_root(env={"HF_HUB_CACHE": "/some/other/cache"})
    assert (rule2, path2) == ("env:HF_HUB_CACHE", Path("/some/other/cache"))


@pytest.mark.realcache
def test_live_probe_reports_expected_arrangement(real_cache):
    info = probe_cache_root(real_cache, read_mounts())
    assert info.exists is True
    assert info.model_count == 4                      # acceptance criterion
    assert info.symlinked_models == []
    assert info.bind_mounted_models == []
    assert info.readonly_models == []
    assert info.problems == []                        # acceptance criterion
    assert info.mount is not None and info.mount.fstype == "ext4"  # acceptance: ext4
    assert info.read_only is False


@pytest.mark.realcache
def test_live_probe_performance(real_cache):
    start = time.perf_counter()
    probe_cache_root(real_cache, read_mounts())
    elapsed = time.perf_counter() - start
    # Design target is <50 ms; keep a generous CI-safe bound but report the real number.
    assert elapsed < 1.0, f"probe_cache_root took {elapsed*1000:.1f} ms"
