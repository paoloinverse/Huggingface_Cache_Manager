"""SP-03 — hub-level blob index & refcounts (build_blob_index + helpers).

Covers the shared-blob safety core (master plan §4.4): classic real blobs,
2-hop cascade targets in the hub store, .refs sidecar union, orphans, broken
links and *.incomplete bookkeeping. Metadata-only — synthetic caches under
``tmp_path`` only; the live-cache test reads, never mutates.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from tests.conftest import build_model
from hf_analyst.models import ModelEntry
from hf_analyst.scanner import (
    blob_refcount_for,
    build_blob_index,
    read_refs_sidecar,
    shared_blobs_of,
)


# --------------------------------------------------------------------------- #
# layouts & refcounts
# --------------------------------------------------------------------------- #
def test_classic_layout_real_blobs_refcount_one(classic_cache):
    index = build_blob_index(classic_cache.root)
    assert len(index) == 5                      # 3 + 2 classic blobs, all distinct
    for m in classic_cache.models:
        for blob_id in m.blobs.values():
            ref = index[m.path / "blobs" / blob_id]
            assert ref.refcount == 1 and not ref.shared     # self-referencing entry
            assert not ref.is_hub_blob and not ref.is_incomplete
            assert ref.size > 0
            assert ref.referrers == (f"{m.dirname}/blobs/{blob_id}",)


def test_shared_layout_cascade_targets_and_shared_refcount(shared_blob_cache):
    root = shared_blob_cache.root
    problems: list[str] = []
    index = build_blob_index(root, problems=problems)
    assert problems == []

    qwen = shared_blob_cache.model("unsloth/Qwen4-35B-A3B-GGUF")
    nokeep = shared_blob_cache.model("nokeepai/Qwen4-35B-A3B-Unbound-GGUF")
    rel = "Q8_0/Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf"
    shared_id = qwen.blobs[rel]
    assert shared_id == nokeep.blobs["Q8_0/Qwen4-35B-A3B-Unbound-Q8_0-00001-of-00002.gguf"]

    hub = root / "blobs" / shared_id[:2] / shared_id
    ref = index[hub]                            # keyed by the REAL path (req. 6)
    # acceptance: shared blob → refcount == 2, shared is True
    assert ref.is_hub_blob and ref.shared and ref.refcount == 2
    assert set(ref.referrers) == {
        f"{qwen.dirname}/blobs/{shared_id}",
        f"{nokeep.dirname}/blobs/{shared_id}",
    }
    # the private hub blobs of each model stay unshared (refcount 1)
    for m in (qwen, nokeep):
        for rel_path, blob_id in m.blobs.items():
            if blob_id == shared_id:
                continue
            ref2 = index[hub.parent.parent / blob_id[:2] / blob_id]
            assert ref2.is_hub_blob and ref2.refcount == 1 and not ref2.shared


def test_sidecars_and_marker_never_blobs(shared_blob_cache):
    root = shared_blob_cache.root
    index = build_blob_index(root)
    names = [k.name for k in index]
    assert not any(n.endswith(".refs") or n.endswith(".lock") for n in names)  # req. 7
    assert ".huggingface-shared-blobs" not in names
    assert all(not n.startswith(".") for n in names)   # blob ids are hex, nothing hidden leaks in


def test_missing_refs_sidecar_scan_still_counts(tmp_path: Path):
    """Test plan: refcount stays right from the directory scan alone."""
    root = tmp_path / "solo" / "hub"
    root.mkdir(parents=True)
    m = build_model(root, "solo", "model", {"w.bin": b"solo-shared-payload" * 4},
                    layout="shared")
    blob_id = m.blobs["w.bin"]
    sidecar = root / "blobs" / blob_id[:2] / f"{blob_id}.refs"
    assert sidecar.exists()
    sidecar.unlink()                             # python unlink, never shell rm (ADL-7)

    index = build_blob_index(root)
    ref = index[root / "blobs" / blob_id[:2] / blob_id]
    assert ref.refcount == 1 and not ref.shared


def test_refs_sidecar_unions_with_scan(tmp_path: Path):
    """Test plan: scan finds one real symlink, .refs adds a ghost → refcount 2."""
    root = tmp_path / "uni" / "hub"
    root.mkdir(parents=True)
    m = build_model(root, "acme", "u", {"w.bin": b"union-payload" * 3}, layout="shared")
    blob_id = m.blobs["w.bin"]
    sidecar = root / "blobs" / blob_id[:2] / f"{blob_id}.refs"
    with sidecar.open("a", encoding="utf-8") as fh:      # ghost referrer, no file on disk
        fh.write(f"models--ghost--repo/blobs/{blob_id}\n")

    index = build_blob_index(root)
    ref = index[root / "blobs" / blob_id[:2] / blob_id]
    assert ref.refcount == 2 and ref.shared              # union, deduped (req. 6)
    assert f"models--ghost--repo/blobs/{blob_id}" in ref.referrers


def test_orphan_hub_blob_refcount_zero(tmp_path: Path):
    root = tmp_path / "orph" / "hub"
    (root / "blobs" / "ff").mkdir(parents=True)
    orphan = root / "blobs" / "ff" / ("f" * 64)
    orphan.write_bytes(b"orphan")

    index = build_blob_index(root)                      # no models at all
    ref = index[orphan]
    assert ref.is_hub_blob and ref.refcount == 0        # reclaimable orphan (req. 6)
    assert not ref.shared and ref.size == len(b"orphan")


def test_broken_model_blob_symlink_recorded(tmp_path: Path):
    root = tmp_path / "brk" / "hub"
    root.mkdir(parents=True)
    m = build_model(root, "acme", "m", {"c.json": b"{}"})
    dead_id = "0" * 64
    dead_link = m.path / "blobs" / dead_id
    os.symlink(os.path.relpath(root / "blobs" / "00" / dead_id, dead_link.parent), dead_link)

    problems: list[str] = []
    index = build_blob_index(root, problems=problems)
    missing_target = root / "blobs" / "00" / dead_id
    assert missing_target in index                      # recorded, not dropped (req. 6)
    ref = index[missing_target]
    assert ref.size == 0 and ref.refcount == 1 and not ref.shared
    assert ref.referrers == (f"{m.dirname}/blobs/{dead_id}",)
    assert any("broken blob symlink" in p for p in problems)


def test_incomplete_files_flagged_without_referrers(partial_cache):
    root = partial_cache.root
    m = partial_cache.model("acme/half-downloaded")
    index = build_blob_index(root)

    inc_keys = [k for k in index if k.name.endswith(".incomplete")]
    assert len(inc_keys) == 1 and inc_keys[0].parent == m.path / "blobs"
    ref = index[inc_keys[0]]
    # req. 7: blob-but-invalid → flagged, no referrer of its own (nothing can point at it)
    assert ref.is_incomplete and ref.refcount == 0 and not ref.shared and ref.size > 0

    ok = index[m.path / "blobs" / m.blobs["config.json"]]
    assert ok.refcount == 1 and not ok.is_incomplete


def test_incomplete_in_hub_store_flagged(tmp_path: Path):
    root = tmp_path / "hubinc" / "hub"
    (root / "blobs" / "ee").mkdir(parents=True)
    inc = root / "blobs" / "ee" / ("e" * 62 + ".incomplete")
    inc.write_bytes(b"half-a-hub-download")

    index = build_blob_index(root)
    ref = index[inc]
    assert ref.is_incomplete and ref.is_hub_blob and ref.refcount == 0


# --------------------------------------------------------------------------- #
# read_refs_sidecar (req. 5)
# --------------------------------------------------------------------------- #
def test_read_refs_sidecar(tmp_path: Path):
    blob = tmp_path / "blobs" / "aa" / ("a" * 64)
    blob.parent.mkdir(parents=True)
    blob.write_bytes(b"x")

    assert read_refs_sidecar(blob) == []                # missing → [] (req. 5)
    sidecar = Path(str(blob) + ".refs")
    sidecar.write_text(
        "# advisory bookkeeping\n\nmodels--a--b/blobs/sha1\n   models--c--d/blobs/sha2  \n",
        encoding="utf-8",
    )
    assert read_refs_sidecar(blob) == ["models--a--b/blobs/sha1", "models--c--d/blobs/sha2"]

    sidecar.write_bytes(b"\xff\xfe not utf-8")           # undecodable → [] (req. 5)
    assert read_refs_sidecar(blob) == []


# --------------------------------------------------------------------------- #
# helpers: blob_refcount_for / shared_blobs_of (req. 8)
# --------------------------------------------------------------------------- #
def test_helpers_on_shared_blob_cache(shared_blob_cache):
    index = build_blob_index(shared_blob_cache.root)

    qwen = ModelEntry(org="unsloth", name="Qwen4-35B-A3B-GGUF")
    # its 4 blobs: the shared hub blob (rc 2) + three private ones (each rc 1) → 5
    assert blob_refcount_for(qwen, index) == 5
    sid = shared_blob_cache.model("unsloth/Qwen4-35B-A3B-GGUF").blobs[
        "Q8_0/Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf"
    ]
    assert shared_blobs_of(qwen, index) == [shared_blob_cache.root / "blobs" / sid[:2] / sid]

    bge = ModelEntry(org="unsloth", name="bge-small-en-v1.5")   # classic, private only
    assert blob_refcount_for(bge, index) == 2
    assert shared_blobs_of(bge, index) == []


def test_helpers_on_external_symlinked_model(external_model_cache):
    """Move & Symlink state: referrer strings use the cache-root dirname even when
    the model dir is a symlink to cold storage."""
    index = build_blob_index(external_model_cache.root)
    me = ModelEntry(org="acme", name="moved-model")
    assert blob_refcount_for(me, index) == 2            # config.json + safetensors, private
    assert shared_blobs_of(me, index) == []


def test_helpers_with_empty_index(tmp_path: Path):
    me = ModelEntry(org="acme", name="nothing")
    assert blob_refcount_for(me, {}) == 0
    assert shared_blobs_of(me, {}) == []


# --------------------------------------------------------------------------- #
# live cache (read-only reference; skipped when absent)
# --------------------------------------------------------------------------- #
@pytest.mark.realcache
def test_live_cache_blob_index(real_cache: Path):
    from hf_analyst.scanner import iter_snapshot_files

    t0 = time.perf_counter()
    index = build_blob_index(real_cache)
    dt_s = time.perf_counter() - t0
    hub_blobs = [k for k, v in index.items() if v.is_hub_blob]
    shared = [(k, v) for k, v in index.items() if v.shared]
    print(
        f"[live] build_blob_index: {dt_s*1000:.1f} ms · keys={len(index)} "
        f"hub={len(hub_blobs)} shared={len(shared)} "
        f"(total blob bytes {sum(v.size for v in index.values())/2**30:.1f} GiB)"
    )

    # req. 9: < 1 s on the live cache — metadata only, zero blob-content reads
    assert dt_s < 1.0

    # acceptance baseline (measured 2026-12-16): the blob whose model-level entries
    # are named 537fac73… is shared by the two Qwen models. Note: hub-store names
    # differ from referrer-entry ids on this cache, so match on the REFERRER strings;
    # .refs union + scan of both symlinks must dedupe to exactly refcount 2 (not 4).
    matches = [
        (k, v) for k, v in index.items()
        if any("537fac73" in r for r in v.referrers)
    ]
    assert len(matches) == 1, f"expected one blob referenced as 537fac73…, got {len(matches)}"
    key, ref = matches[0]
    print(f"[live] shared blob: {key} · refcount={ref.refcount} · referrers={list(ref.referrers)}")
    assert ref.is_hub_blob and ref.shared and ref.refcount == 2

    # acceptance baseline: every model dir traces snapshot entries without raising
    model_dirs = sorted(p for p in real_cache.iterdir() if p.name.startswith("models--"))
    total_files = 0
    statuses: dict[str, int] = {}
    for mdir in model_dirs:
        files = iter_snapshot_files(mdir)
        assert files, f"{mdir.name}: no snapshot entries"
        total_files += len(files)
        from hf_analyst.scanner import trace_chain
        for f in files[:50]:                       # spot-check chains (metadata only)
            st = trace_chain(f).status.value
            statuses[st] = statuses.get(st, 0) + 1
    print(f"[live] models={len(model_dirs)} files_traced(first-50-each)={sum(statuses.values())} "
          f"statuses={statuses}")
    assert total_files > 0
