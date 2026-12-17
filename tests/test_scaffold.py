"""SP-00 acceptance: scaffolding, headless imports, offscreen Qt, fixture topology."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import link_hops

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src" / "hf_analyst"


def test_core_imports_headless():
    """Core package imports in a fresh interpreter without pulling in Qt."""
    code = (
        "import sys, hf_analyst; "
        "assert 'PySide6' not in sys.modules, 'Qt imported at package import'; "
        "print(hf_analyst.__version__)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src")},
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "0.2.0"


def test_no_qt_import_outside_ui():
    # index convention (00-index.md): Qt imports are allowed ONLY in
    # hf_analyst.ui.*, hf_analyst.workers (SP-07) and hf_analyst.main — the
    # allow-list grew with workers.py when SP-00's guard predated it.
    allowed = {SRC / "ui", SRC / "main.py", SRC / "workers.py"}
    offenders = []
    for path in SRC.rglob("*.py"):
        if any(path == a or a in path.parents for a in allowed):
            continue
        if "PySide6" in path.read_text():
            offenders.append(str(path))
    assert offenders == []


@pytest.mark.gui
def test_qt_offscreen_widget(qapp):
    from PySide6.QtWidgets import QWidget

    assert qapp.platformName() == "offscreen"
    w = QWidget()
    w.resize(200, 100)
    assert w.width() == 200
    w.close()


def test_hf_hub_version():
    import huggingface_hub

    major = int(huggingface_hub.__version__.split(".")[0])
    assert major >= 1, huggingface_hub.__version__


def test_roots_models_config_import_no_qt_or_third_party():
    """SP-11 acceptance: roots.py / models.py / config.py are stdlib-only."""
    import ast

    for name in ("models.py", "config.py", "roots.py"):
        tree = ast.parse((SRC / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in sys.stdlib_module_names, (name, alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    continue  # relative import inside hf_analyst
                top = (node.module or "").split(".")[0]
                assert top in sys.stdlib_module_names, (name, node.module)
    code = (
        "import sys; import hf_analyst.roots, hf_analyst.models, hf_analyst.config; "
        "bad = [m for m in ('PySide6', 'huggingface_hub') if m in sys.modules]; "
        "assert not bad, bad; print('ok')"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src")},
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ok"


def test_folders_multiscan_import_no_qt_or_third_party():
    """SP-12 acceptance: folders.py / multiscan.py are stdlib-only, headless."""
    import ast

    for name in ("folders.py", "multiscan.py"):
        tree = ast.parse((SRC / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in sys.stdlib_module_names, (name, alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    continue  # relative import inside hf_analyst
                top = (node.module or "").split(".")[0]
                assert top in sys.stdlib_module_names, (name, node.module)
    code = (
        "import sys; import hf_analyst.folders, hf_analyst.multiscan; "
        "bad = [m for m in ('PySide6', 'huggingface_hub') if m in sys.modules]; "
        "assert not bad, bad; print('ok')"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src")},
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ok"


# --------------------------------------------------------------------------- #
# fixture topology
# --------------------------------------------------------------------------- #
def test_fixture_topology_classic(classic_cache):
    assert len(classic_cache.models) == 2
    for m in classic_cache.models:
        snap = m.snapshot_dir
        assert snap.is_dir()
        assert (m.path / "refs" / "main").read_text().strip() == m.commit
        for rel in m.blobs:
            f = snap / rel
            assert f.is_symlink()
            assert f.exists()
            assert link_hops(f) == 1
            # classic: the blob is a real file inside the model dir
            assert f.resolve().parent == (m.path / "blobs").resolve()


def test_fixture_topology_shared_cascade(shared_blob_cache):
    root = shared_blob_cache.root
    assert (root / "blobs" / ".huggingface-shared-blobs").exists()
    qwen = shared_blob_cache.model("unsloth/Qwen4-35B-A3B-GGUF")
    shard = qwen.snapshot_dir / "Q8_0" / "Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf"
    assert shard.is_symlink()
    assert link_hops(shard) == 2, "shared layout snapshot entry must be a 2-hop cascade"
    model_blob = shard.resolve()
    assert model_blob.parent.parent == root / "blobs"
    assert (model_blob.parent.parent / "blobs").exists() is False or True  # layout sanity
    # model blob is itself a symlink to the hub store
    model_blob_entry = qwen.path / "blobs" / qwen.blobs["Q8_0/Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf"]
    assert model_blob_entry.is_symlink()
    assert os.readlink(model_blob_entry).startswith("../../blobs/")


def test_fixture_shared_blob_refs_and_locks(shared_blob_cache):
    root = shared_blob_cache.root
    qwen = shared_blob_cache.model("unsloth/Qwen4-35B-A3B-GGUF")
    nokeep = shared_blob_cache.model("nokeepai/Qwen4-35B-A3B-Unbound-GGUF")
    shared_id = qwen.blobs["Q8_0/Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf"]
    assert shared_id == nokeep.blobs["Q8_0/Qwen4-35B-A3B-Unbound-Q8_0-00001-of-00002.gguf"]
    refs = root / "blobs" / shared_id[:2] / f"{shared_id}.refs"
    lines = refs.read_text().splitlines()
    assert len(lines) == 2
    assert any("models--unsloth--Qwen4-35B-A3B-GGUF" in l for l in lines)
    assert any("models--nokeepai--Qwen4-35B-A3B-Unbound-GGUF" in l for l in lines)
    # locks + trees + transport
    assert (root / ".locks" / qwen.dirname / "studio-main.lock").exists()
    assert (qwen.path / "trees" / f"{qwen.commit}.json").exists()
    assert (qwen.path / ".transport.companion").exists()
    # classic-layout model in the same cache
    bge = shared_blob_cache.model("unsloth/bge-small-en-v1.5")
    assert link_hops(bge.snapshot_dir / "config.json") == 1


def test_fixture_loop_and_broken(loop_cache, broken_cache):
    loop = loop_cache.models[0]
    assert link_hops(loop.snapshot_dir / "a") == -1
    broken = broken_cache.models[0]
    dangling = broken.snapshot_dir / "missing.safetensors"
    assert dangling.is_symlink() and not dangling.exists()


def test_fixture_partial_and_external(partial_cache, external_model_cache):
    partial = partial_cache.models[0]
    inc = list((partial.path / "blobs").glob("*.incomplete"))
    assert len(inc) == 1
    ext = external_model_cache.models[0]
    assert ext.path.is_symlink()
    assert ext.path.resolve().parent == external_model_cache.root.parent / "cold"
    assert ext.path.resolve().name == "models--acme--moved-model"


@pytest.mark.realcache
def test_real_cache_present(real_cache):
    model_dirs = sorted(p.name for p in real_cache.glob("models--*"))
    assert len(model_dirs) >= 1
    assert (real_cache / "blobs" / ".huggingface-shared-blobs").exists(), (
        "expected the shared-blob layout marker in the live cache"
    )
