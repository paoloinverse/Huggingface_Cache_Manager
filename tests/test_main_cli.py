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
