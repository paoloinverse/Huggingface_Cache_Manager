"""SP-03 — symlink chain tracer (trace_chain) & snapshot walks.

All synthetic caches live under pytest ``tmp_path`` (ADL-6); the live cache is
only read, never mutated. Loop-safety and the MAX_HOPS cap are the acceptance
core here: a circular link must come back as LOOP in well under a millisecond
and a 50-link chain must stop at exactly MAX_HOPS.
"""
from __future__ import annotations

import os
import time
import types
from pathlib import Path

import pytest

from hf_analyst.models import LinkStatus
from hf_analyst.scanner import (
    MAX_HOPS,
    iter_snapshot_files,
    resolve_snapshot_entries,
    trace_chain,
)


# --------------------------------------------------------------------------- #
# trace_chain — happy paths
# --------------------------------------------------------------------------- #
def test_real_file(tmp_path: Path):
    f = tmp_path / "plain.bin"
    f.write_bytes(b"x" * 10)
    ch = trace_chain(f)
    assert ch.status is LinkStatus.REAL
    assert ch.hop_count == 0
    assert ch.final_target == f            # start itself for REAL (req. 1)
    assert ch.final_exists is True
    assert ch.cross_device is False
    assert ch.error is None
    assert ch.label == "Real file"


def test_one_hop_classic(classic_cache):
    m = classic_cache.model("acme/tiny-bert")
    snap = m.snapshot_dir / "model.safetensors"
    real_blob = m.path / "blobs" / m.blobs["model.safetensors"]

    ch = trace_chain(snap)
    # acceptance: classic layout → hop_count == 1, status SYMLINK, same device
    assert ch.status is LinkStatus.SYMLINK
    assert ch.hop_count == 1
    assert ch.label == "1-hop"
    assert ch.final_target == real_blob     # clean path — no ".." segments (ADL-15)
    assert ".." not in str(ch.final_target)
    assert ch.final_exists is True
    assert ch.cross_device is False
    assert ch.hops[0].raw_target == os.readlink(snap)   # verbatim raw target


def test_two_hop_cascade_shared(shared_blob_cache):
    root = shared_blob_cache.root
    m = shared_blob_cache.model("unsloth/Qwen4-35B-A3B-GGUF")
    rel = "Q8_0/Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf"
    snap = m.snapshot_dir / rel
    blob_id = m.blobs[rel]
    hub_blob = root / "blobs" / blob_id[:2] / blob_id

    ch = trace_chain(snap)
    # acceptance: snapshot → model-blob symlink → hub blob = CASCADED, 2 hops
    assert ch.status is LinkStatus.CASCADED
    assert ch.hop_count == 2                # ADL-4: links traversed, not path depth
    assert ch.label == "Cascaded (2-hop)"
    assert ch.final_target == hub_blob      # acceptance: lands in hub/blobs/<xx>/
    assert ".." not in str(ch.final_target)
    assert ch.final_exists is True
    # each hop stays visible with its verbatim raw target (never collapsed by resolve())
    assert ch.hops[0].path == snap
    assert ch.hops[0].raw_target == os.readlink(snap)
    assert ch.hops[1].path == m.path / "blobs" / blob_id     # the model-blob symlink
    assert ch.hops[1].raw_target.startswith("../../blobs/")


def test_three_hop_chain_label(tmp_path: Path):
    real = tmp_path / "real.bin"
    real.write_bytes(b"data")
    for i, nxt in ((0, "l1"), (1, "l2"), (2, "real.bin")):
        os.symlink(nxt, tmp_path / f"l{i}")
    ch = trace_chain(tmp_path / "l0")
    assert ch.status is LinkStatus.CASCADED
    assert ch.hop_count == 3
    assert ch.label == "Cascaded (3-hop)"
    assert ch.final_target == real


def test_absolute_target_verbatim(tmp_path: Path):
    real = tmp_path / "t.bin"
    real.write_bytes(b"z")
    link = tmp_path / "link"
    os.symlink(str(real), link)             # absolute raw target
    ch = trace_chain(link)
    assert ch.status is LinkStatus.SYMLINK
    assert ch.hops[0].raw_target == str(real)   # kept verbatim, not rewritten
    assert ch.final_target == real


def test_relative_with_dotdot(tmp_path: Path):
    deep = tmp_path / "a" / "b" / "c"
    deep.mkdir(parents=True)
    target = tmp_path / "target.bin"
    target.write_bytes(b"q")
    link = deep / "link"
    os.symlink("../../../target.bin", link)
    ch = trace_chain(link)
    assert ch.status is LinkStatus.SYMLINK
    # textual normpath collapses the ".." without any per-hop resolve() (ADL-15)
    assert ch.final_target == target
    assert ".." not in str(ch.final_target)


# --------------------------------------------------------------------------- #
# trace_chain — broken / loop / denied paths
# --------------------------------------------------------------------------- #
def test_broken_final_target(broken_cache):
    m = broken_cache.model("acme/broken-links")
    snap = m.snapshot_dir / "missing.safetensors"

    ch = trace_chain(snap)
    assert ch.status is LinkStatus.BROKEN   # edge-case matrix: no crash, flagged
    assert ch.final_exists is False
    assert ch.hop_count == 1                # the link itself exists; its target doesn't
    assert ch.error                         # OSError message recorded, never raised

    entries = {e.rel_path: e for e in resolve_snapshot_entries(m.path)}
    broken = entries["missing.safetensors"]
    assert broken.chain.status is LinkStatus.BROKEN and broken.size == 0


def test_self_loop(tmp_path: Path):
    link = tmp_path / "self"
    os.symlink("self", link)
    ch = trace_chain(link)
    assert ch.status is LinkStatus.LOOP
    assert ch.hop_count == 1


def test_two_link_loop(loop_cache):
    m = loop_cache.model("acme/looping")
    for name in ("a", "b"):
        ch = trace_chain(m.snapshot_dir / name)
        assert ch.status is LinkStatus.LOOP
        assert ch.hop_count == 2            # a→b, b→a; revisiting the inode stops it


def test_loop_traced_in_under_1ms(loop_cache):
    """Acceptance: LOOP in <1 ms, must not hang."""
    m = loop_cache.model("acme/looping")
    target = m.snapshot_dir / "a"
    trace_chain(target)                     # warm-up (first call touches caches)
    t0 = time.perf_counter_ns()
    ch = trace_chain(target)
    elapsed_ms = (time.perf_counter_ns() - t0) / 1e6
    assert ch.status is LinkStatus.LOOP
    assert elapsed_ms < 1.0, f"loop tracing took {elapsed_ms:.3f} ms (target < 1 ms)"


def test_max_hops_cap_stops_at_40(tmp_path: Path):
    d = tmp_path / "chain"
    d.mkdir()
    n = MAX_HOPS + 10                       # 50-link chain per the test plan
    (d / "real.bin").write_bytes(b"end")
    for i in range(n):
        nxt = f"link{i + 1:03d}" if i + 1 < n else "real.bin"
        os.symlink(nxt, d / f"link{i:03d}")

    ch = trace_chain(d / "link000")
    assert ch.status is LinkStatus.LOOP     # over-cap chains are reported as LOOP
    assert ch.hop_count == MAX_HOPS         # stops at exactly 40, never hangs
    assert "MAX_HOPS" in (ch.error or "")


def test_permission_denied_on_readlink(tmp_path: Path, monkeypatch):
    real = tmp_path / "r.bin"
    real.write_bytes(b"1")
    link = tmp_path / "l"
    os.symlink(str(real), link)

    def deny(_p):
        raise PermissionError(13, "Permission denied")

    # object form (SP-02 test note: the 3-positional string form misbehaves here)
    monkeypatch.setattr(os, "readlink", deny)
    ch = trace_chain(link)
    assert ch.status is LinkStatus.DENIED
    assert "Permission denied" in (ch.error or "")


def test_permission_denied_on_lstat(tmp_path: Path, monkeypatch):
    f = tmp_path / "f.bin"
    f.write_bytes(b"1")

    def deny(*_a, **_k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(os, "lstat", deny)
    ch = trace_chain(f)
    assert ch.status is LinkStatus.DENIED
    assert "Permission denied" in (ch.error or "")


def test_cross_device_flag_via_monkeypatched_stat(tmp_path: Path, monkeypatch):
    parent = tmp_path / "devA"
    other = tmp_path / "devB"
    other.mkdir()
    real = other / "blob.bin"
    real.write_bytes(b"x" * 8)
    link = parent / "link"          # note: parent may not exist yet — create via mkdir
    parent.mkdir(exist_ok=True)
    os.symlink(str(real), link)

    parent_key, final_key = str(link.parent), str(real)

    def fake_stat(p, *a, **k):
        s = os.path.normpath(str(p))
        if s == parent_key:
            return types.SimpleNamespace(st_dev=7)
        if s == final_key:
            return types.SimpleNamespace(st_dev=9)
        st = os.lstat(s)             # everything else (incl. exists()) gets the truth
        return types.SimpleNamespace(st_dev=st.st_dev, st_mode=st.st_mode)

    monkeypatch.setattr(os, "stat", fake_stat)
    ch = trace_chain(link)
    assert ch.status is LinkStatus.SYMLINK
    assert ch.cross_device is True


def test_cross_device_false_when_same_dev(tmp_path: Path, monkeypatch):
    real = tmp_path / "blob.bin"
    real.write_bytes(b"x")
    link = tmp_path / "link"
    os.symlink(str(real), link)

    def fake_stat(p, *a, **k):       # no special-casing → both ends get the real dev
        st = os.lstat(p)
        return types.SimpleNamespace(st_dev=st.st_dev, st_mode=st.st_mode)

    monkeypatch.setattr(os, "stat", fake_stat)
    ch = trace_chain(link)
    assert ch.cross_device is False


# --------------------------------------------------------------------------- #
# iter_snapshot_files / resolve_snapshot_entries (req. 3–4)
# --------------------------------------------------------------------------- #
def test_iter_snapshot_files_nested_hidden_and_broken(gguf_cache, tmp_path: Path):
    m = gguf_cache.model("unsloth/Qwen4-35B-A3B-GGUF")
    snap = m.snapshot_dir
    os.symlink("../../blobs/" + "ab" * 20, snap / ".hidden-link")   # hidden + broken
    (snap / ".dotfile").write_bytes(b"real-dot-file")               # hidden real file

    found = iter_snapshot_files(m.path)
    rels = sorted(str(p.relative_to(snap)) for p in found)
    assert rels == [
        ".dotfile",
        ".hidden-link",
        "MTP/dflash-Qwen4-35B-A3B-Q8_0.gguf",
        "Q8_0/Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf",
        "Q8_0/Qwen4-35B-A3B-Q8_0-00002-of-00002.gguf",
        "README.md",
        "mmproj-BF16.gguf",
    ]
    # directories never appear; symlinks (incl. broken) do
    assert all(p.is_file() or p.is_symlink() for p in found)
    # deterministic output order
    assert found == sorted(found, key=str)


def test_iter_snapshot_files_empty_and_missing(tmp_path: Path):
    empty_model = tmp_path / "models--x--y"
    (empty_model / "snapshots").mkdir(parents=True)
    assert iter_snapshot_files(empty_model) == []     # req. 3: empty → []
    assert iter_snapshot_files(tmp_path / "no-such-model") == []


def test_resolve_snapshot_entries_sizes_and_defaults(classic_cache):
    m = classic_cache.model("acme/tiny-bert")
    entries = {e.rel_path: e for e in resolve_snapshot_entries(m.path)}
    assert set(entries) == {"config.json", "model.safetensors", "tokenizer.json"}

    st = entries["model.safetensors"]
    assert st.chain is not None and st.chain.status is LinkStatus.SYMLINK
    assert st.size == len(b"safetensors-payload-0001" * 8)   # st_size of final target
    assert st.quant is None and st.is_weight is False        # SP-04 fills these (req. 4)


def test_resolve_snapshot_entries_two_hop_sizes(shared_blob_cache):
    m = shared_blob_cache.model("nokeepai/Qwen4-35B-A3B-Unbound-GGUF")
    entries = {e.rel_path: e for e in resolve_snapshot_entries(m.path)}
    shard = entries["Q8_0/Qwen4-35B-A3B-Unbound-Q8_0-00001-of-00002.gguf"]
    assert shard.chain.status is LinkStatus.CASCADED and shard.chain.hop_count == 2
    # size comes from the hub blob's st_size even through the 2-hop cascade
    expected = len(b"SHARED-WEIGHT-BLOCK-" * 64)
    assert shard.size == expected
