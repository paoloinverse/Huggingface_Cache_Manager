"""SP-06 acceptance tests — ``hf_analyst.main`` CLI modes.

Covers the subplan test plan: ``--scan-only`` JSON (explicit --cache and env
discovery), ``--self-test`` exit code + ``models=N`` log line, unknown flag →
exit 2.  ``XDG_CONFIG_HOME`` is redirected so no test ever reads or writes the
developer's real config file.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hf_analyst.main import main


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Empty temp XDG dir → Config.load() returns pure defaults in every test."""
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))


# --------------------------------------------------------------------------- #
# --scan-only (headless JSON; no QApplication involved)
# --------------------------------------------------------------------------- #
def test_scan_only_prints_json_with_cache_arg(capsys, classic_cache):
    rc = main(["--scan-only", "--cache", str(classic_cache.root)])
    data = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert isinstance(data["models"], list) and len(data["models"]) == 2
    assert Path(data["cache_root"]) == classic_cache.root
    assert data["source"] == "argument"


def test_scan_only_discovers_root_without_cache_arg(capsys, classic_cache, monkeypatch):
    monkeypatch.setenv("HF_HUB_CACHE", str(classic_cache.root))
    rc = main(["--scan-only"])
    data = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert Path(data["cache_root"]) == classic_cache.root
    assert data["source"] == "env:HF_HUB_CACHE"


def test_scan_only_missing_root_still_emits_valid_json(capsys, tmp_path):
    missing = tmp_path / "nope"
    rc = main(["--scan-only", "--cache", str(missing)])
    data = json.loads(capsys.readouterr().out)

    assert rc == 0  # scan_cache never raises for a missing root
    assert data["models"] == []


# --------------------------------------------------------------------------- #
# --self-test (offscreen GUI smoke) & argparse error handling
#
# The self-test runs ``app.exec()`` behind a shown window, which — measured
# empirically 2026-12-17 — stops nested QEventLoop timer dispatch for any
# LATER pytest-qt ``waitUntil`` in the same process (harmless in real use,
# where exec() is the last call of a fresh process).  Running it as a
# subprocess therefore keeps the acceptance test faithful to the shipped CLI
# *and* immune to that in-process hazard; see tracking.md SP-06 entry.
# --------------------------------------------------------------------------- #
def test_self_test_exits_zero_with_models_line(classic_cache, tmp_path):
    # the autouse isolated_config fixture already created this empty XDG dir
    env = dict(
        os.environ,
        QT_QPA_PLATFORM="offscreen",
        XDG_CONFIG_HOME=str(tmp_path / "xdg"),
        HF_HUB_CACHE=str(classic_cache.root),
    )
    t0 = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-m", "hf_analyst", "--self-test"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(Path(__file__).resolve().parents[1]),
        timeout=30,
    )
    elapsed = time.monotonic() - t0

    assert proc.returncode == 0, proc.stderr
    assert "models=2" in proc.stdout   # the greppable handoff line for SP-10
    assert "complete=2" in proc.stdout
    assert elapsed < 5.0               # acceptance: under 5 s (800 ms close timer)


def test_unknown_flag_exits_2():
    with pytest.raises(SystemExit) as excinfo:
        main(["--totally-unknown-flag"])
    assert excinfo.value.code == 2


def test_scan_only_help_works(capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "--scan-only" in out and "--self-test" in out


# --------------------------------------------------------------------------- #
# SP-15 — multi-root CLI: --scan-only over every tree, --root, --no-auto-roots
# --------------------------------------------------------------------------- #
from hf_analyst.main import parse_root_spec  # noqa: E402

_AUTO_ENV_VARS = (
    "HF_HUB_CACHE", "HF_HOME", "HUGGINGFACE_HUB_CACHE", "XDG_CACHE_HOME",
    "UNSLOTH_STUDIO_HOME", "STUDIO_HOME", "UNSLOTH_HOME",
)


def _isolate_home(monkeypatch, home):
    """Point discovery at a synthetic home (no ambient HF/Unsloth env vars)."""
    for var in _AUTO_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(home))


def test_scan_only_old_cache_json_keeps_legacy_keys(capsys, classic_cache):
    """Backward compatibility: every pre-SP-15 top-level key is still present."""
    rc = main(["--scan-only", "--cache", str(classic_cache.root)])
    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    for key in ("cache_root", "real_root", "mount", "models", "hub_blobs",
                "total_unique_bytes", "total_logical_bytes", "scanned_at",
                "duration_s", "warnings", "read_only", "source"):
        assert key in data, key
    assert "roots" in data and len(data["roots"]) == 1
    assert data["roots"][0]["kind"] == "hf_cache"
    for m in data["models"]:
        assert m["root_id"] == data["roots"][0]["id"]
        assert m["root_kind"] == "hf_cache"
        assert m["layout"] == "hf_hub"
    for b in data["hub_blobs"]:
        assert b["root_id"] == data["roots"][0]["id"]


def test_scan_only_multi_root_json_schema(capsys, monkeypatch, tmp_path,
                                          classic_cache, generic_models):
    """No --cache/--root: every discovered root is scanned and JSON is tagged."""
    home = tmp_path / "home"
    home.mkdir()
    _isolate_home(monkeypatch, home)
    monkeypatch.setenv("HF_HUB_CACHE", str(classic_cache.root))
    rc = main(["--scan-only", "--root", f"models:{generic_models}"])
    data = json.loads(capsys.readouterr().out)

    assert rc == 0
    kinds = [r["kind"] for r in data["roots"]]
    assert kinds == ["hf_cache", "models_folder"]
    root_ids = {r["id"] for r in data["roots"]}
    assert Path(data["cache_root"]) == classic_cache.root
    assert data["source"] == "env:HF_HUB_CACHE"
    assert data["total_logical_bytes"] == sum(m["size_logical"] for m in data["models"])
    assert data["total_unique_bytes"] == sum(r["total_unique_bytes"] for r in data["roots"])
    for m in data["models"]:
        assert m["root_id"] in root_ids
        assert m["root_kind"] in ("hf_cache", "models_folder")
        assert m["layout"] in ("hf_hub", "flat", "publisher_model")
    # models are ordered by root: the 2 HF models first, the 2 folder models after
    assert [m["repo_id"] for m in data["models"]] == [
        "acme/tiny-bert", "acme/tiny-gpt", "acme/shared-model", "flat-model",
    ]
    folder_root = data["roots"][1]
    assert folder_root["user_defined"] is True
    assert folder_root["source"] == "cli"
    assert folder_root["model_count"] == 2
    assert Path(folder_root["path"]) == generic_models


def test_root_flag_aliases_and_repeatable(capsys, tmp_path, monkeypatch,
                                          classic_cache, external_hf_cache,
                                          unsloth_models, lmstudio_models,
                                          generic_models):
    _isolate_home(monkeypatch, tmp_path)
    monkeypatch.setenv("HF_HUB_CACHE", str(classic_cache.root))
    rc = main([
        "--scan-only", "--no-auto-roots",
        "--root", f"hf_external:{external_hf_cache.root}",
        "--root", f"unsloth:{unsloth_models}",
        "--root", f"lmstudio:{lmstudio_models}",
        "--root", f"models:{generic_models}",
        "--root", f"hf:{tmp_path / 'second_hub'}",
    ])
    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    kinds = [r["kind"] for r in data["roots"]]
    assert kinds == ["hf_cache", "hf_cache_external", "unsloth", "lmstudio",
                     "models_folder", "hf_cache"]
    # --root entries are run-only user roots tagged source=cli
    for r in data["roots"][1:]:
        assert r["user_defined"] is True and r["source"] == "cli"
    # the external HF root is HF-hub layout; the folder roots are not
    assert data["roots"][1]["layout"] == "hf_hub"
    assert data["roots"][2]["layout"] != "hf_hub"


def test_parse_root_spec_normalises_aliases():
    assert parse_root_spec("hf:/a/b") == ("hf_cache", "/a/b")
    assert parse_root_spec("hf_cache:/a") == ("hf_cache", "/a")
    assert parse_root_spec("hf_external:/a") == ("hf_cache_external", "/a")
    assert parse_root_spec("hf_cache_external:/a") == ("hf_cache_external", "/a")
    assert parse_root_spec("unsloth:/a") == ("unsloth", "/a")
    assert parse_root_spec("lmstudio:/a") == ("lmstudio", "/a")
    assert parse_root_spec("models:/a") == ("models_folder", "/a")
    assert parse_root_spec("models_folder:/a") == ("models_folder", "/a")
    # paths may contain colons — only the first one splits
    assert parse_root_spec("models:/a:b/c") == ("models_folder", "/a:b/c")
    assert parse_root_spec("HF:/a") == ("hf_cache", "/a")


@pytest.mark.parametrize("bad", [
    "no-colon-here", "bogus:/tmp", ":/tmp", "models:", "models:   ", "",
])
def test_root_flag_malformed_exits_2(bad):
    with pytest.raises(SystemExit) as excinfo:
        main(["--scan-only", "--root", bad])
    assert excinfo.value.code == 2


def test_root_flag_is_run_only_and_not_saved(capsys, tmp_path, monkeypatch,
                                             classic_cache, generic_models):
    _isolate_home(monkeypatch, tmp_path)
    monkeypatch.setenv("HF_HUB_CACHE", str(classic_cache.root))
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    rc = main(["--scan-only", "--no-auto-roots", "--root", f"models:{generic_models}"])
    data = json.loads(capsys.readouterr().out)
    assert rc == 0 and len(data["roots"]) == 2
    cfg_file = xdg / "hf-cache-analyst" / "config.json"
    assert not cfg_file.exists(), "--scan-only must never write the config"

    # a later run without --root does not know about the run-only tree
    rc2 = main(["--scan-only", "--no-auto-roots"])
    data2 = json.loads(capsys.readouterr().out)
    assert rc2 == 0
    assert [r["kind"] for r in data2["roots"]] == ["hf_cache"]


def test_no_auto_roots_drops_unsloth_and_lmstudio(capsys, monkeypatch,
                                                  multi_root_home):
    _isolate_home(monkeypatch, multi_root_home.home)

    rc = main(["--scan-only"])
    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    kinds = [r["kind"] for r in data["roots"]]
    assert kinds == ["hf_cache", "unsloth", "lmstudio"]
    assert len(data["models"]) == 7          # 3 HF + 2 Unsloth + 2 LM Studio

    rc2 = main(["--scan-only", "--no-auto-roots"])
    data2 = json.loads(capsys.readouterr().out)
    assert rc2 == 0
    assert [r["kind"] for r in data2["roots"]] == ["hf_cache"]
    assert len(data2["models"]) == 3


def test_cache_with_root_overrides_primary_and_appends_extras(
    capsys, monkeypatch, tmp_path, classic_cache, generic_models
):
    _isolate_home(monkeypatch, tmp_path)
    rc = main([
        "--scan-only", "--no-auto-roots",
        "--cache", str(classic_cache.root),
        "--root", f"models:{generic_models}",
    ])
    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert len(data["roots"]) == 2
    primary = data["roots"][0]
    assert primary["kind"] == "hf_cache"
    assert Path(primary["path"]) == classic_cache.root
    assert primary["source"] == "argument"
    assert Path(data["cache_root"]) == classic_cache.root
    assert data["roots"][1]["kind"] == "models_folder"
    assert len(data["models"]) == 4


def test_scan_only_is_qt_free_subprocess(classic_cache, tmp_path):
    """--scan-only must never import PySide6 (headless contract, req. 4)."""
    code = (
        "import sys, io, contextlib\n"
        "from hf_analyst.main import main\n"
        "buf = io.StringIO()\n"
        f"with contextlib.redirect_stdout(buf): rc = main(['--scan-only', '--cache', {str(classic_cache.root)!r}])\n"
        "assert rc == 0\n"
        "assert 'PySide6' not in sys.modules, 'Qt imported by --scan-only'\n"
        "print('ok')\n"
    )
    env = dict(os.environ, XDG_CONFIG_HOME=str(tmp_path / "xdg"))
    env.pop("HF_HOME", None)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, env=env,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"


def test_self_test_reports_roots_and_per_root_counts(classic_cache, generic_models,
                                                     tmp_path):
    env = dict(
        os.environ,
        QT_QPA_PLATFORM="offscreen",
        XDG_CONFIG_HOME=str(tmp_path / "xdg"),
        HF_HUB_CACHE=str(classic_cache.root),
    )
    env.pop("HF_HOME", None)
    proc = subprocess.run(
        [sys.executable, "-m", "hf_analyst", "--self-test",
         "--no-auto-roots", "--root", f"models:{generic_models}"],
        capture_output=True, text=True, env=env, timeout=60,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    assert proc.returncode == 0, proc.stderr
    first = next(line for line in proc.stdout.splitlines() if line.startswith("[self-test] roots="))
    assert "roots=2 " in first
    assert "models=4" in first and "complete=4" in first
    per_root = [line for line in proc.stdout.splitlines()
                if line.startswith("[self-test]   root=")]
    assert len(per_root) == 2
    assert any("kind=hf_cache" in line and "models=2" in line for line in per_root)
    assert any("kind=models_folder" in line and "models=2" in line for line in per_root)


def test_self_test_failed_root_exits_nonzero(classic_cache, tmp_path):
    """A root whose scan raises makes --self-test exit 1 (req. 3)."""
    # a --root pointing at a regular file: discovery keeps it, scan reports the
    # problem without raising; force the failure marker through an extra root
    # that cannot be read as a folder -> use a file path.
    bad = tmp_path / "not_a_dir"
    bad.write_text("x")
    env = dict(
        os.environ,
        QT_QPA_PLATFORM="offscreen",
        XDG_CONFIG_HOME=str(tmp_path / "xdg"),
        HF_HUB_CACHE=str(classic_cache.root),
    )
    env.pop("HF_HOME", None)
    proc = subprocess.run(
        [sys.executable, "-m", "hf_analyst", "--self-test", "--no-auto-roots",
         "--root", f"models:{bad}"],
        capture_output=True, text=True, env=env, timeout=60,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    # not-a-dir is an existing root that cannot be scanned → the smoke test fails
    assert proc.returncode == 1
    assert "roots=2" in proc.stdout
    assert "FAILED" in proc.stderr
