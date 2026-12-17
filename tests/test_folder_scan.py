"""SP-12 — folder-layout scanner tests (``hf_analyst.folders``).

All synthetic under ``tmp_path``; the live cache is never touched here.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from hf_analyst.folders import (
    FOLDER_INCOMPLETE_PATTERNS,
    classify_folder_state,
    collect_model_files,
    detect_folder_layout,
    folder_model_dirs,
    folder_quants,
    scan_models_folder,
)
from hf_analyst.models import (
    CacheScan,
    CacheState,
    Cancelled,
    LayoutKind,
    LinkStatus,
    ModelEntry,
    MountInfo,
    RootKind,
)
from hf_analyst.scanner import MountTable, trace_chain


def mkdirs(*paths: Path) -> Path:
    for p in paths:
        p.mkdir(parents=True, exist_ok=True)
    return paths[0]


def model_by_id(scan: CacheScan, repo_id: str) -> ModelEntry:
    for m in scan.models:
        if m.repo_id == repo_id:
            return m
    raise KeyError(repo_id)


class FakeCancel:
    """Cancel token that raises after ``fail_at`` polls (1 = immediately)."""

    def __init__(self, fail_at: int = 1):
        self.fail_at = fail_at
        self.calls = 0

    def raise_if_cancelled(self) -> None:
        self.calls += 1
        if self.calls >= self.fail_at:
            raise Cancelled()


# --------------------------------------------------------------------------- #
# layout detection & enumeration
# --------------------------------------------------------------------------- #
def test_detect_folder_layout_variants(lmstudio_models, unsloth_models, generic_models, classic_cache, tmp_path):
    assert detect_folder_layout(lmstudio_models) is LayoutKind.PUBLISHER_MODEL
    assert detect_folder_layout(unsloth_models) is LayoutKind.PUBLISHER_MODEL  # mixed flat+org
    assert detect_folder_layout(generic_models) is LayoutKind.PUBLISHER_MODEL
    flat_only = mkdirs(tmp_path / "flat_only" / "m1")
    (flat_only / "w.gguf").write_bytes(b"x")
    assert detect_folder_layout(flat_only.parent) is LayoutKind.FLAT
    assert detect_folder_layout(mkdirs(tmp_path / "empty")) is LayoutKind.UNKNOWN
    assert detect_folder_layout(classic_cache.root) is LayoutKind.HF_HUB
    assert detect_folder_layout(tmp_path / "missing") is LayoutKind.UNKNOWN


def test_folder_model_dirs_enumerates_and_skips(lmstudio_models, unsloth_models):
    found = folder_model_dirs(lmstudio_models)
    ids = {(org + "/" + name if org else name, layout) for _p, org, name, layout in found}
    assert ids == {
        ("lmstudio-community/Qwen3-8B-GGUF", LayoutKind.PUBLISHER_MODEL),
        ("lmstudio-community/Half-GGUF", LayoutKind.PUBLISHER_MODEL),
    }
    # docs-only, hidden .internal and non-dirs skipped

    found = folder_model_dirs(unsloth_models)
    ids = {(org + "/" + name if org else name, layout) for _p, org, name, layout in found}
    assert ("Llama-3.2-1B-Instruct", LayoutKind.FLAT) in ids
    assert ("unsloth/Llama-3.2-3B-Instruct", LayoutKind.PUBLISHER_MODEL) in ids
    assert ("mlx-community/Llama-3.2-1B-4bit", LayoutKind.PUBLISHER_MODEL) in ids


def test_folder_model_dirs_skips_models_prefix_and_reports_warnings(tmp_path):
    root = mkdirs(tmp_path / "root")
    mkdirs(root / "models--acme--x")
    (root / "models--acme--x" / "w.gguf").write_bytes(b"x")
    mkdirs(root / "real" / "m")
    (root / "real" / "m" / "w.gguf").write_bytes(b"x")
    # incomplete marker in a non-model directory → warning
    junk = mkdirs(root / "junk")
    (junk / "thing.gguf.part").write_bytes(b"p")
    warnings: list[str] = []
    found = folder_model_dirs(root, warnings=warnings)
    assert [name for _p, org, name, _l in found] == ["m"]
    assert any("incomplete" in w for w in warnings)


def test_folder_model_dirs_missing_root_never_raises(tmp_path):
    warnings: list[str] = []
    assert folder_model_dirs(tmp_path / "nope", warnings=warnings) == []
    assert warnings


# --------------------------------------------------------------------------- #
# scan_models_folder — LM Studio / Unsloth fixtures
# --------------------------------------------------------------------------- #
def test_scan_lmstudio_folder_states_quants_sizes(lmstudio_models):
    scan = scan_models_folder(
        lmstudio_models, kind=RootKind.LMSTUDIO, root_id="lm:1"
    )
    assert isinstance(scan, CacheScan)
    assert scan.cache_root == lmstudio_models
    assert scan.real_root is not None
    assert scan.hub_blobs == []
    assert [m.repo_id for m in scan.models] == [
        "lmstudio-community/Half-GGUF",
        "lmstudio-community/Qwen3-8B-GGUF",
    ]

    complete = model_by_id(scan, "lmstudio-community/Qwen3-8B-GGUF")
    assert complete.state is CacheState.COMPLETE
    assert complete.layout is LayoutKind.PUBLISHER_MODEL
    assert complete.org == "lmstudio-community"
    assert complete.name == "Qwen3-8B-GGUF"
    assert complete.root_id == "lm:1"
    assert complete.root_kind is RootKind.LMSTUDIO
    assert "Q4_K_M" in complete.quantizations
    assert "BF16" in complete.quantizations
    assert complete.primary_quant == "Q4_K_M"
    assert complete.shared_blobs == []
    assert complete.snapshots == [] and complete.refs == {}
    expected_size = sum(
        p.stat().st_size for p in complete.path.iterdir() if p.is_file()
    )
    assert complete.size_logical == expected_size
    assert complete.size_shared == 0
    assert complete.size_exclusive == expected_size
    rel_paths = {f.rel_path for f in complete.files}
    assert "Qwen3-8B-Q4_K_M.gguf" in rel_paths
    assert any(f.is_weight and f.quant == "Q4_K_M" for f in complete.files)
    assert complete.chains and all(isinstance(c, object) for c in complete.chains.values())

    partial = model_by_id(scan, "lmstudio-community/Half-GGUF")
    assert partial.state is CacheState.PARTIAL
    assert partial.incomplete_files == ["Half-Q4_K_S.gguf.incomplete"]

    # single root entry filled
    assert len(scan.roots) == 1
    root = scan.roots[0]
    assert root.id == "lm:1"
    assert root.kind is RootKind.LMSTUDIO
    assert root.path == lmstudio_models
    assert root.exists is True
    assert root.model_count == 2
    assert root.layout is LayoutKind.PUBLISHER_MODEL
    assert root.total_logical_bytes == scan.total_logical_bytes
    assert root.total_unique_bytes == scan.total_unique_bytes
    assert scan.total_logical_bytes == sum(m.size_logical for m in scan.models)


def test_scan_unsloth_folder_flat_and_org(unsloth_models):
    scan = scan_models_folder(unsloth_models, kind=RootKind.UNSLOTH, root_id="us:1")
    by_id = {m.repo_id: m for m in scan.models}
    assert set(by_id) == {
        "Llama-3.2-1B-Instruct",
        "unsloth/Llama-3.2-3B-Instruct",
        "mlx-community/Llama-3.2-1B-4bit",
    }
    flat = by_id["Llama-3.2-1B-Instruct"]
    assert flat.layout is LayoutKind.FLAT
    assert flat.org == "" and flat.name == "Llama-3.2-1B-Instruct"
    assert flat.quantizations == ["BF16"]
    assert flat.primary_quant == "BF16"
    assert flat.state is CacheState.COMPLETE
    assert flat.size_logical == 200 + len('{"torch_dtype": "bfloat16"}')

    org = by_id["unsloth/Llama-3.2-3B-Instruct"]
    assert org.layout is LayoutKind.PUBLISHER_MODEL
    assert org.org == "unsloth"
    assert org.quantizations == ["BF16"]

    mlx = by_id["mlx-community/Llama-3.2-1B-4bit"]
    assert mlx.state is CacheState.COMPLETE          # unknown method tolerated
    assert mlx.quantizations                      # non-empty label


# --------------------------------------------------------------------------- #
# HF-hub delegation
# --------------------------------------------------------------------------- #
def test_folder_root_that_is_hf_hub_delegates_to_scan_cache(classic_cache, shared_blob_cache):
    scan = scan_models_folder(
        classic_cache.root, root_id="ext:1", kind=RootKind.HF_CACHE_EXTERNAL
    )
    assert {m.repo_id for m in scan.models} == {"acme/tiny-bert", "acme/tiny-gpt"}
    for m in scan.models:
        assert m.root_id == "ext:1"
        assert m.root_kind is RootKind.HF_CACHE_EXTERNAL
        assert m.layout is LayoutKind.HF_HUB
        assert m.state is CacheState.COMPLETE
        assert m.snapshots and m.refs               # HF inventory present
    assert len(scan.roots) == 1
    assert scan.roots[0].layout is LayoutKind.HF_HUB
    assert scan.roots[0].id == "ext:1"

    shared_scan = scan_models_folder(shared_blob_cache.root, root_id="ext:2",
                                     kind=RootKind.HF_CACHE_EXTERNAL)
    assert shared_scan.hub_blobs
    assert all(b.root_id == "ext:2" for b in shared_scan.hub_blobs)
    assert any(m.shared_blobs for m in shared_scan.models)  # refcounts/cascades intact


# --------------------------------------------------------------------------- #
# file collection: hidden, sidecars, broken/loop, hardlinks
# --------------------------------------------------------------------------- #
def test_collect_model_files_hidden_sidecars_and_sizes(tmp_path):
    mdir = mkdirs(tmp_path / "m")
    (mdir / "model.gguf").write_bytes(b"w" * 100)
    (mdir / ".hidden").write_bytes(b"h" * 50)
    (mdir / "download.lock").write_bytes(b"")
    (mdir / "abc.refs").write_bytes(b"")
    nested = mkdirs(mdir / "sub" / "deep")
    (nested / "shard-2.gguf").write_bytes(b"s" * 30)
    old = mdir / "old.lock"
    old.write_bytes(b"")
    os.utime(old, (time.time() - 90000, time.time() - 90000))

    files, problems = collect_model_files(mdir)
    rel = {f.rel_path for f in files}
    assert rel == {"model.gguf", "sub/deep/shard-2.gguf"}
    assert problems == []

    scan = scan_models_folder(tmp_path)
    m = model_by_id(scan, "m")
    # hidden file counted in sizes, excluded from display
    assert m.size_logical == 100 + 50 + 30
    assert all(f.rel_path != ".hidden" for f in m.files)
    assert any(str(p).endswith("download.lock") for p in m.lock_files)
    assert len(m.stale_locks) == 1 and m.stale_locks[0].endswith("old.lock")
    assert m.state is CacheState.COMPLETE  # locks never change state


def test_broken_and_loop_symlinks_abort_fast(tmp_path):
    root = mkdirs(tmp_path / "root")
    broken = mkdirs(root / "broken")
    (broken / "model.gguf").write_bytes(b"x" * 10)
    os.symlink("does-not-exist.gguf", broken / "missing.gguf")

    looped = mkdirs(root / "looped")
    (looped / "model.gguf").write_bytes(b"x" * 10)
    os.symlink("b", looped / "a")
    os.symlink("a", looped / "b")

    scan = scan_models_folder(root)
    b = model_by_id(scan, "broken")
    assert b.state is CacheState.ABORTED
    assert any("broken symlink: missing.gguf" in p for p in b.problems)
    l = model_by_id(scan, "looped")
    assert l.state is CacheState.ABORTED
    assert any("symlink loop" in p for p in l.problems)
    # chains carry the statuses
    statuses = {f.rel_path: f.chain.status for f in l.files if f.chain is not None}
    assert LinkStatus.LOOP in statuses.values()


def test_hardlink_and_symlink_aliases_count_once(tmp_path):
    mdir = mkdirs(tmp_path / "aliased")
    src = mdir / "model.gguf"
    src.write_bytes(b"z" * 128)
    os.link(src, mdir / "hardlink.gguf")
    os.symlink(src, mdir / "symlink.gguf")
    files, problems = collect_model_files(mdir)
    assert problems == []
    assert len(files) == 3
    scan = scan_models_folder(tmp_path)
    m = model_by_id(scan, "aliased")
    assert m.size_logical == 128
    assert m.state is CacheState.COMPLETE


def test_collect_model_files_broken_link_problem(tmp_path):
    mdir = mkdirs(tmp_path / "m")
    (mdir / "model.gguf").write_bytes(b"x")
    os.symlink("nope.gguf", mdir / "dangling.gguf")
    files, problems = collect_model_files(mdir)
    assert any("broken symlink: dangling.gguf" in p for p in problems)
    assert any(f.rel_path == "dangling.gguf" and f.size == 0 for f in files)


# --------------------------------------------------------------------------- #
# quant detection
# --------------------------------------------------------------------------- #
def test_folder_quants_filename_config_yaml_and_corrupt(tmp_path):
    # filename tokens + mmproj exclusion
    m1 = mkdirs(tmp_path / "m1")
    (m1 / "model-Q4_K_M.gguf").write_bytes(b"a" * 10)
    (m1 / "mmproj-F16.gguf").write_bytes(b"b" * 5)
    files, _ = collect_model_files(m1)
    labels, primary = folder_quants(files, m1)
    assert labels == ["Q4_K_M"]
    assert primary == "Q4_K_M"

    # config.json only (safetensors)
    m2 = mkdirs(tmp_path / "m2")
    (m2 / "model.safetensors").write_bytes(b"a" * 10)
    (m2 / "config.json").write_text('{"torch_dtype": "bfloat16"}', encoding="utf-8")
    files, _ = collect_model_files(m2)
    assert folder_quants(files, m2) == (["BF16"], "BF16")

    # model.yaml only when nothing else produced a label
    m3 = mkdirs(tmp_path / "m3")
    (m3 / "model.bin").write_bytes(b"a" * 10)
    (m3 / "model.yaml").write_text("quant: q8_0  # comment\n", encoding="utf-8")
    files, _ = collect_model_files(m3)
    assert folder_quants(files, m3) == (["Q8_0"], "Q8_0")

    # corrupt config.json / model.yaml tolerated → unknown
    m4 = mkdirs(tmp_path / "m4")
    (m4 / "model.bin").write_bytes(b"a" * 10)
    (m4 / "config.json").write_text("{not json", encoding="utf-8")
    (m4 / "model.yaml").write_text("::: not yaml :::\n", encoding="utf-8")
    files, _ = collect_model_files(m4)
    assert folder_quants(files, m4) == (["unknown"], "unknown")

    # no weights at all
    m5 = mkdirs(tmp_path / "m5")
    (m5 / "README.md").write_text("x", encoding="utf-8")
    files, _ = collect_model_files(m5)
    assert folder_quants(files, m5) == ([], "unknown")


def test_folder_quants_config_label_appended_after_gguf(tmp_path):
    m = mkdirs(tmp_path / "m")
    (m / "x-Q4_K_M.gguf").write_bytes(b"a" * 100)
    (m / "config.json").write_text(
        '{"quantization_config": {"quant_method": "awq", "bits": 4}}', encoding="utf-8"
    )
    files, _ = collect_model_files(m)
    labels, primary = folder_quants(files, m)
    assert labels == ["Q4_K_M", "AWQ-4bit"]
    assert primary == "Q4_K_M"


# --------------------------------------------------------------------------- #
# state matrix
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("pattern", FOLDER_INCOMPLETE_PATTERNS)
def test_classify_folder_state_incomplete_patterns(tmp_path, pattern):
    mdir = mkdirs(tmp_path / "m")
    (mdir / "model.gguf").write_bytes(b"x" * 16)
    marker = mdir / ("model.gguf" + pattern[1:])
    marker.write_bytes(b"p")
    files, problems = collect_model_files(mdir)
    incomplete = [f.rel_path for f in files if f.rel_path == marker.name]
    state, probs = classify_folder_state(
        mdir, files=files, problems=problems, incomplete_files=incomplete, locks=[]
    )
    assert state is CacheState.PARTIAL
    assert any("incomplete download" in p for p in probs)


def test_classify_folder_state_aborted_variants(tmp_path):
    empty = mkdirs(tmp_path / "empty")
    state, probs = classify_folder_state(empty, files=[], problems=[])
    assert state is CacheState.ABORTED
    assert any("empty" in p for p in probs)

    noweights = mkdirs(tmp_path / "noweights")
    (noweights / "README.md").write_text("docs", encoding="utf-8")
    files, problems = collect_model_files(noweights)
    state, probs = classify_folder_state(noweights, files=files, problems=problems)
    assert state is CacheState.ABORTED
    assert any("no model weights found" in p for p in probs)

    missing = tmp_path / "missing"
    state, probs = classify_folder_state(missing, files=[], problems=[])
    assert state is CacheState.ABORTED
    assert any("unreadable model directory" in p for p in probs)


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores permission bits")
def test_unreadable_subdir_and_root_never_raise(tmp_path):
    root = mkdirs(tmp_path / "root")
    mdir = mkdirs(root / "m")
    (mdir / "model.gguf").write_bytes(b"x" * 8)
    locked = mkdirs(mdir / "locked")
    os.chmod(locked, 0)
    try:
        scan = scan_models_folder(root)
        m = model_by_id(scan, "m")
        assert any("permission denied" in p for p in m.problems)
        assert m.state is CacheState.COMPLETE  # weight at root still present
    finally:
        os.chmod(locked, 0o755)

    locked_root = mkdirs(tmp_path / "locked_root")
    os.chmod(locked_root, 0)
    try:
        scan = scan_models_folder(locked_root)
        assert scan.models == []
        assert scan.warnings
    finally:
        os.chmod(locked_root, 0o755)


# --------------------------------------------------------------------------- #
# sizes & sharing
# --------------------------------------------------------------------------- #
def test_sizes_shared_across_models_no_double_count(generic_models):
    scan = scan_models_folder(generic_models, root_id="gen:1")
    flat = model_by_id(scan, "flat-model")
    pub = model_by_id(scan, "acme/shared-model")
    shared_size = (generic_models.parent / "shared_weights.bin").stat().st_size
    assert flat.size_logical == 100 + shared_size
    assert flat.size_shared == shared_size
    assert flat.size_exclusive == 100
    assert pub.size_logical == 80 + shared_size
    assert pub.size_shared == shared_size
    assert pub.size_exclusive == 80
    assert scan.total_unique_bytes == 100 + 80 + shared_size
    assert scan.total_logical_bytes == flat.size_logical + pub.size_logical
    assert scan.total_unique_bytes < scan.total_logical_bytes
    assert flat.shared_blobs == [] and pub.shared_blobs == []


# --------------------------------------------------------------------------- #
# symlinked model dir, mount RO, cancel, stubs, JSON
# --------------------------------------------------------------------------- #
def test_external_symlink_model_dir(tmp_path):
    root = mkdirs(tmp_path / "root")
    outside = mkdirs(tmp_path / "outside" / "moved")
    (outside / "model.gguf").write_bytes(b"o" * 40)
    os.symlink(outside, root / "moved-model")
    inside = mkdirs(tmp_path / "root" / "inside-src")
    (inside / "model.gguf").write_bytes(b"i" * 20)
    # a symlink whose target stays inside the root
    os.symlink(inside, root / "inner-link")
    scan = scan_models_folder(root)
    moved = model_by_id(scan, "moved-model")
    assert moved.external_symlink is True
    assert moved.state is CacheState.COMPLETE
    assert moved.size_logical == 40
    assert model_by_id(scan, "inner-link").external_symlink is False


def test_read_only_mount_propagates(tmp_path):
    root = mkdirs(tmp_path / "ro")
    mdir = mkdirs(root / "m")
    (mdir / "model.gguf").write_bytes(b"x" * 10)
    table = MountTable([
        MountInfo(
            device="/dev/fake",
            mountpoint=tmp_path,
            fstype="ext4",
            options=("ro",),
            read_only=True,
        )
    ])
    scan = scan_models_folder(root, mounts=table)
    assert scan.read_only is True
    assert scan.roots[0].read_only is True
    assert model_by_id(scan, "m").read_only is True
    assert scan.roots[0].mount is not None


def test_cancel_between_models_raises(lmstudio_models):
    with pytest.raises(Cancelled):
        scan_models_folder(lmstudio_models, cancel=FakeCancel(1))
    # cancel after a few polls still raises (between models / during walk)
    with pytest.raises(Cancelled):
        scan_models_folder(lmstudio_models, cancel=FakeCancel(3))


def test_model_stub_on_exception(lmstudio_models, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr("hf_analyst.folders._scan_one_folder_model", boom)
    scan = scan_models_folder(lmstudio_models)
    assert len(scan.models) == 2
    for m in scan.models:
        assert m.state is CacheState.UNKNOWN
        assert any("scan failed: RuntimeError: kaboom" in p for p in m.problems)
    assert any("model scan failed" in w for w in scan.warnings)


def test_folder_scan_json_round_trip(lmstudio_models):
    scan = scan_models_folder(lmstudio_models, root_id="lm:1", kind=RootKind.LMSTUDIO)
    restored = CacheScan.from_json(scan.to_json())
    assert restored.to_dict() == scan.to_dict()


def test_performance_100_models_1000_files(tmp_path):
    root = mkdirs(tmp_path / "many")
    for i in range(100):
        mdir = root / f"model-{i:03d}"
        mdir.mkdir(parents=True)
        for j in range(10):
            (mdir / f"file-{j}.bin").write_bytes(b"x" * 8)
        (mdir / "model.gguf").write_bytes(b"w" * 16)
    t0 = time.perf_counter()
    scan = scan_models_folder(root)
    elapsed = time.perf_counter() - t0
    assert len(scan.models) == 100
    assert elapsed < 1.0, f"folder scan too slow: {elapsed:.3f}s"


def test_scan_missing_folder_root_never_raises(tmp_path):
    scan = scan_models_folder(tmp_path / "missing")
    assert scan.models == []
    assert len(scan.roots) == 1
    assert scan.roots[0].exists is False
    assert any("root does not exist" in p for p in scan.roots[0].problems)
    assert scan.warnings
