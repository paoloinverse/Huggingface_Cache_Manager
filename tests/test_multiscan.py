"""SP-12 — multi-root scan orchestrator tests (``hf_analyst.multiscan``)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hf_analyst import models as models_mod
from hf_analyst import multiscan as multiscan_mod
from hf_analyst.config import Config
from hf_analyst.models import (
    CacheScan,
    Cancelled,
    LayoutKind,
    ModelEntry,
    ModelRoot,
    RootKind,
)
from hf_analyst.multiscan import merge_root_scans, root_for_model, scan_roots
from hf_analyst.roots import make_root
from hf_analyst.scanner import MountTable, scan_cache


class CountingCancel:
    """Cancel token raising after ``fail_at`` polls (1 = on first poll)."""

    def __init__(self, fail_at: int = 1):
        self.fail_at = fail_at
        self.calls = 0

    def raise_if_cancelled(self) -> None:
        self.calls += 1
        if self.calls >= self.fail_at:
            raise Cancelled()


def mkroot(kind, path, label, *, enabled=True, source="test") -> ModelRoot:
    return make_root(kind, path, label=label, source=source, enabled=enabled)


def five_roots(classic_cache, unsloth_models, lmstudio_models, external_hf_cache, generic_models):
    return [
        mkroot(RootKind.HF_CACHE, classic_cache.root, "HF"),
        mkroot(RootKind.UNSLOTH, unsloth_models, "Unsloth"),
        mkroot(RootKind.LMSTUDIO, lmstudio_models, "LM Studio"),
        mkroot(RootKind.HF_CACHE_EXTERNAL, external_hf_cache.root, "Ext HF"),
        mkroot(RootKind.MODELS_FOLDER, generic_models, "Models"),
    ]


def by_repo(scan: CacheScan, repo_id: str) -> ModelEntry:
    for m in scan.models:
        if m.repo_id == repo_id:
            return m
    raise KeyError(repo_id)


# --------------------------------------------------------------------------- #
# five-root scan
# --------------------------------------------------------------------------- #
def test_scan_roots_five_roots_tags_order_totals(
    classic_cache, unsloth_models, lmstudio_models, external_hf_cache, generic_models
):
    roots = five_roots(classic_cache, unsloth_models, lmstudio_models,
                       external_hf_cache, generic_models)
    scan = scan_roots(roots, config=Config())

    expected_counts = [2, 3, 2, 1, 2]
    assert [r.model_count for r in scan.roots] == expected_counts
    assert len(scan.models) == sum(expected_counts)

    root_by_id = {r.id: r for r in scan.roots}
    root_order = {r.id: i for i, r in enumerate(scan.roots)}
    for m in scan.models:
        assert m.root_id in root_by_id
        assert m.root_kind is root_by_id[m.root_id].kind
        assert isinstance(m.layout, LayoutKind)
    # ordering: root order first, then repo_id.lower()
    keys = [(root_order[m.root_id], m.repo_id.lower(), str(m.path)) for m in scan.models]
    assert keys == sorted(keys)

    # specific tags
    assert by_repo(scan, "acme/tiny-bert").root_kind is RootKind.HF_CACHE
    assert by_repo(scan, "acme/tiny-bert").layout is LayoutKind.HF_HUB
    assert by_repo(scan, "Llama-3.2-1B-Instruct").root_kind is RootKind.UNSLOTH
    assert by_repo(scan, "Llama-3.2-1B-Instruct").layout is LayoutKind.FLAT
    assert by_repo(scan, "lmstudio-community/Qwen3-8B-GGUF").root_kind is RootKind.LMSTUDIO
    assert by_repo(scan, "lmstudio-community/Qwen3-8B-GGUF").layout is LayoutKind.PUBLISHER_MODEL
    assert by_repo(scan, "acme/external-model").root_kind is RootKind.HF_CACHE_EXTERNAL
    assert by_repo(scan, "flat-model").root_kind is RootKind.MODELS_FOLDER

    # per-root totals filled
    for r in scan.roots:
        assert r.exists is True
        assert r.model_count > 0
        assert r.total_logical_bytes > 0
        assert r.total_unique_bytes > 0
        assert r.layout is not LayoutKind.UNKNOWN
        assert r.mount is not None

    # top-level backwards-compatible fields = primary HF root
    assert scan.cache_root == classic_cache.root
    assert scan.real_root == scan.roots[0].real_path
    assert scan.source == "test"
    assert scan.total_unique_bytes == sum(r.total_unique_bytes for r in scan.roots)
    assert scan.total_logical_bytes == sum(m.size_logical for m in scan.models)
    assert len(scan.roots) == 5

    restored = CacheScan.from_json(scan.to_json())
    assert restored.to_dict() == scan.to_dict()


def test_scan_roots_hub_blobs_tagged(shared_blob_cache, lmstudio_models):
    roots = [
        mkroot(RootKind.HF_CACHE, shared_blob_cache.root, "HF"),
        mkroot(RootKind.LMSTUDIO, lmstudio_models, "LM"),
    ]
    scan = scan_roots(roots)
    assert scan.hub_blobs
    assert all(b.root_id == roots[0].id for b in scan.hub_blobs)
    assert scan.roots[0].model_count == 3


# --------------------------------------------------------------------------- #
# merge_root_scans — duplicates, nested, primary selection
# --------------------------------------------------------------------------- #
def test_duplicate_models_deduped_first_root_wins(lmstudio_models):
    r1 = mkroot(RootKind.MODELS_FOLDER, lmstudio_models, "First")
    r2 = mkroot(RootKind.LMSTUDIO, lmstudio_models, "Second")
    scan = scan_roots([r1, r2])
    assert [m.repo_id for m in scan.models] == [
        "lmstudio-community/Half-GGUF",
        "lmstudio-community/Qwen3-8B-GGUF",
    ]
    assert all(m.root_id == r1.id for m in scan.models)
    assert scan.roots[0].model_count == 2
    assert scan.roots[1].model_count == 0
    assert any("duplicate model" in w and "already in First" in w
               for w in scan.roots[1].warnings)
    assert any("duplicate model" in w for w in scan.warnings)


def test_nested_roots_kept_with_overlapping_warning(tmp_path):
    outer = tmp_path / "outer"
    (outer / "top").mkdir(parents=True)
    (outer / "top" / "w.gguf").write_bytes(b"t" * 20)
    inner = outer / "inner"
    (inner / "sub").mkdir(parents=True)
    (inner / "sub" / "w.gguf").write_bytes(b"s" * 30)

    r_outer = mkroot(RootKind.MODELS_FOLDER, outer, "Outer")
    r_inner = mkroot(RootKind.MODELS_FOLDER, inner, "Inner")
    scan = scan_roots([r_outer, r_inner])
    assert len(scan.roots) == 2
    assert any("overlapping roots" in w for w in scan.warnings)
    assert scan.models  # both roots scanned, duplicates handled


def test_primary_selection_without_hf_root(lmstudio_models, generic_models):
    r1 = mkroot(RootKind.LMSTUDIO, lmstudio_models, "LM")
    r2 = mkroot(RootKind.MODELS_FOLDER, generic_models, "Gen")
    scan = scan_roots([r1, r2])
    assert scan.cache_root == r1.path
    assert scan.source == r1.source

    r1.enabled = False
    r2.enabled = False
    scan2 = scan_roots([r1, r2])
    assert scan2.cache_root is None
    assert scan2.source == ""
    assert scan2.models == []
    assert [r.model_count for r in scan2.roots] == [0, 0]


def test_primary_selection_prefers_hf_kind(classic_cache, lmstudio_models):
    r_lm = mkroot(RootKind.LMSTUDIO, lmstudio_models, "LM")
    r_hf = mkroot(RootKind.HF_CACHE, classic_cache.root, "HF")
    scan = scan_roots([r_lm, r_hf])
    assert scan.cache_root == classic_cache.root
    assert scan.roots[0].display_name == "LM"  # order preserved
    # models still ordered by root order (LM first)
    assert scan.models[0].root_id == r_lm.id


def test_merge_root_scans_pure_helper():
    r1 = ModelRoot(id="r1", kind=RootKind.HF_CACHE, path=Path("/x"), label="One",
                   source="s1", enabled=True, total_unique_bytes=10)
    r2 = ModelRoot(id="r2", kind=RootKind.MODELS_FOLDER, path=Path("/y"), label="Two",
                   source="s2", enabled=True, total_unique_bytes=20)
    m1 = ModelEntry(repo_id="org/b", path=Path("/x/b"), real_path=Path("/x/b"), size_logical=5)
    m1.root_id = "r1"
    m2 = ModelEntry(repo_id="org/a", path=Path("/x/a"), real_path=Path("/x/a"), size_logical=7)
    m2.root_id = "r1"
    m3 = ModelEntry(repo_id="zzz", path=Path("/y/z"), real_path=Path("/y/z"), size_logical=3)
    m3.root_id = "r2"
    s1 = CacheScan(cache_root=Path("/x"), real_root=Path("/x"), models=[m1, m2],
                   total_unique_bytes=10, total_logical_bytes=12, source="s1")
    s2 = CacheScan(cache_root=Path("/y"), real_root=Path("/y"), models=[m3],
                   total_unique_bytes=20, total_logical_bytes=3, source="s2")
    merged = merge_root_scans([s1, s2], [r1, r2])
    assert [m.repo_id for m in merged.models] == ["org/a", "org/b", "zzz"]
    assert merged.cache_root == Path("/x")
    assert merged.total_unique_bytes == 30
    assert merged.total_logical_bytes == 15
    assert merged.roots == [r1, r2]


# --------------------------------------------------------------------------- #
# missing / disabled roots
# --------------------------------------------------------------------------- #
def test_missing_and_disabled_roots(tmp_path, lmstudio_models):
    missing = mkroot(RootKind.MODELS_FOLDER, tmp_path / "missing", "Missing")
    disabled = mkroot(RootKind.LMSTUDIO, lmstudio_models, "Disabled", enabled=False)
    scan = scan_roots([missing, disabled])
    assert scan.models == []
    assert len(scan.roots) == 2

    m_root = scan.roots[0]
    assert m_root.model_count == 0
    assert any(f"root does not exist: {missing.path}" in p for p in m_root.problems)
    assert any("does not exist" in w for w in scan.warnings)

    d_root = scan.roots[1]
    assert d_root.model_count == 0
    assert "disabled" in d_root.warnings
    assert all(m.root_id != d_root.id for m in scan.models)


def test_scan_roots_none_uses_discover_roots(monkeypatch, classic_cache):
    root = mkroot(RootKind.HF_CACHE, classic_cache.root, "Discovered")
    monkeypatch.setattr(multiscan_mod, "discover_roots", lambda *a, **k: [root])
    scan = scan_roots(None)
    assert len(scan.roots) == 1
    assert scan.roots[0].id == root.id
    assert len(scan.models) == 2


# --------------------------------------------------------------------------- #
# progress / cancel / isolation
# --------------------------------------------------------------------------- #
def test_progress_called_once_per_root(
    classic_cache, unsloth_models, lmstudio_models, external_hf_cache, generic_models
):
    roots = five_roots(classic_cache, unsloth_models, lmstudio_models,
                       external_hf_cache, generic_models)
    calls: list[tuple[int, int, str]] = []
    scan = scan_roots(roots, progress=lambda done, total, msg: calls.append((done, total, msg)))
    assert len(calls) == 5
    assert calls == [
        (i, 5, f"scanning {r.display_name}") for i, r in enumerate(roots)
    ]
    assert len(scan.models) == 10


def test_cancel_between_roots(classic_cache, external_hf_cache):
    roots = [
        mkroot(RootKind.HF_CACHE, classic_cache.root, "HF"),
        mkroot(RootKind.HF_CACHE_EXTERNAL, external_hf_cache.root, "Ext"),
    ]
    token = CountingCancel(fail_at=2)
    with pytest.raises(Cancelled):
        scan_roots(roots, cancel=token)
    assert token.calls >= 2

    with pytest.raises(Cancelled):
        scan_roots(roots, cancel=CountingCancel(fail_at=1))


def test_per_root_exception_isolation(monkeypatch, classic_cache, lmstudio_models):
    def boom(*args, **kwargs):
        raise RuntimeError("folder boom")

    monkeypatch.setattr(multiscan_mod, "scan_models_folder", boom)
    hf_root = mkroot(RootKind.HF_CACHE, classic_cache.root, "HF")
    folder_root = mkroot(RootKind.LMSTUDIO, lmstudio_models, "LM")
    scan = scan_roots([hf_root, folder_root])
    assert {m.repo_id for m in scan.models} == {"acme/tiny-bert", "acme/tiny-gpt"}
    assert scan.roots[1].model_count == 0
    assert any("root scan failed: RuntimeError: folder boom" in p
               for p in scan.roots[1].problems)
    assert any("folder boom" in w for w in scan.warnings)


def test_scan_roots_accepts_empty_root_list():
    scan = scan_roots([])
    assert scan.models == []
    assert scan.roots == []
    assert scan.cache_root is None
    assert scan.source == ""


# --------------------------------------------------------------------------- #
# single-root scan_cache compatibility
# --------------------------------------------------------------------------- #
def test_scan_cache_single_root_tags_and_roots_entry(classic_cache):
    scan = scan_cache(classic_cache.root)
    assert len(scan.models) == 2
    assert len(scan.roots) == 1
    root = scan.roots[0]
    assert root.kind is RootKind.HF_CACHE
    assert root.layout is LayoutKind.HF_HUB
    assert root.path == classic_cache.root
    assert root.exists is True
    assert root.source == "argument"
    assert root.model_count == 2
    assert root.total_unique_bytes == scan.total_unique_bytes
    assert root.total_logical_bytes == scan.total_logical_bytes
    assert root.read_only == scan.read_only
    assert root.mount == scan.mount
    for m in scan.models:
        assert m.root_id == root.id
        assert m.root_kind is RootKind.HF_CACHE
        assert m.layout is LayoutKind.HF_HUB
    # positional call keeps working
    scan_pos = scan_cache(classic_cache.root, Config(), MountTable())
    assert [m.repo_id for m in scan_pos.models] == [m.repo_id for m in scan.models]


def test_scan_cache_explicit_root_id_and_kind(classic_cache):
    scan = scan_cache(
        classic_cache.root, root_id="custom:1", root_kind=RootKind.UNSLOTH
    )
    assert scan.roots[0].id == "custom:1"
    assert scan.roots[0].kind is RootKind.UNSLOTH
    for m in scan.models:
        assert m.root_id == "custom:1"
        assert m.root_kind is RootKind.UNSLOTH
        assert m.layout is LayoutKind.HF_HUB


def test_scan_cache_missing_root_fills_roots(tmp_path):
    scan = scan_cache(tmp_path / "nowhere")
    assert scan.models == []
    assert len(scan.roots) == 1
    assert scan.roots[0].exists is False
    assert scan.roots[0].model_count == 0
    assert scan.roots[0].problems
    assert scan.warnings


def test_scan_cache_json_round_trip_and_old_json(classic_cache):
    scan = scan_cache(classic_cache.root)
    restored = CacheScan.from_json(scan.to_json())
    assert restored.to_dict() == scan.to_dict()
    assert restored.roots[0].id == scan.roots[0].id

    old = scan.to_dict()
    old.pop("roots", None)
    for m in old["models"]:
        m.pop("root_id", None)
        m.pop("root_kind", None)
        m.pop("layout", None)
    legacy = CacheScan.from_dict(old)
    assert legacy.roots == []
    assert legacy.models
    assert all(m.root_id == "" for m in legacy.models)
    assert all(m.root_kind is RootKind.HF_CACHE for m in legacy.models)
    assert all(m.layout is LayoutKind.HF_HUB for m in legacy.models)


@pytest.mark.realcache
def test_realcache_scan_roots_read_only(real_cache):
    """SP-12 acceptance: live cache scan via scan_roots is read-only and unchanged."""
    before = sorted(p.name for p in real_cache.iterdir())
    root = mkroot(RootKind.HF_CACHE, real_cache, "HF")
    scan = scan_roots([root])
    single = scan_cache(real_cache)
    assert len(scan.models) == 4
    assert all(m.state.value == "complete" for m in scan.models)
    assert [m.repo_id for m in scan.models] == [m.repo_id for m in single.models]
    assert scan.total_unique_bytes == single.total_unique_bytes
    assert scan.total_logical_bytes == single.total_logical_bytes
    assert scan.cache_root == real_cache
    assert scan.roots[0].model_count == 4
    assert all(m.root_id == root.id for m in scan.models)
    assert sorted(p.name for p in real_cache.iterdir()) == before


def test_root_for_model_reexport(classic_cache, lmstudio_models):
    assert root_for_model is models_mod.root_for_model
    roots = [
        mkroot(RootKind.HF_CACHE, classic_cache.root, "HF"),
        mkroot(RootKind.LMSTUDIO, lmstudio_models, "LM"),
    ]
    scan = scan_roots(roots)
    for m in scan.models:
        r = root_for_model(scan, m)
        assert r is not None
        assert r.id == m.root_id
