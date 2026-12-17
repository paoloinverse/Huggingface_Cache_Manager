"""SP-08 acceptance tests — move *planning* (preflight), headless.

Covers the subplan test plan: destination path building & traversal rejection,
the flattening plan for a 2-hop cascade, re-point plans, every ``MoveBlocked``
code, the 5 % free-space margin boundary, ``dest_inside_source``, read-only
mounts (fake :class:`MountTable` injection), NTFS materialization and preflight
purity.  Nothing here executes a move; execution lives in test_move_execute.py.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import hf_analyst.operations as op
from hf_analyst.models import MountInfo, MoveStyle
from hf_analyst.scanner import MountTable, scan_cache
from tests.conftest import build_model


def model_of(scan, repo_id: str):
    for m in scan.models:
        if m.repo_id == repo_id:
            return m
    raise KeyError(repo_id)


# --------------------------------------------------------------------------- #
# req. 1 — destination layout & traversal rejection
# --------------------------------------------------------------------------- #
def test_build_destination_dir_basic(tmp_path):
    got = op.build_destination_dir(str(tmp_path / "cold"), "unsloth/Qwen4-35B-A3B-GGUF")
    assert got == tmp_path / "cold" / "unsloth" / "Qwen4-35B-A3B-GGUF"


@pytest.mark.parametrize("repo_id", [
    "",
    "nosep",
    "/absolute/name",
    "org/",
    "../escape/x",
    "org/../evil",
    "org//deep",
    "/org/name",
])
def test_build_destination_dir_rejects_traversal(repo_id, tmp_path):
    with pytest.raises(op.MoveBlocked) as ei:
        op.build_destination_dir(str(tmp_path / "cold"), repo_id)
    assert ei.value.code == "unsupported"


# --------------------------------------------------------------------------- #
# req. 2/8 — flattening plan for the shared-blob 2-hop cascade
# --------------------------------------------------------------------------- #
def test_plan_flattens_shared_cascade(shared_blob_cache, tmp_path):
    scan = scan_cache(shared_blob_cache.root)
    model = model_of(scan, "unsloth/Qwen4-35B-A3B-GGUF")
    dest_root = tmp_path / "cold"
    plan = op.preflight_move(model, dest_root, MoveStyle.SYMLINK, scan)

    assert plan.repo_id == "unsloth/Qwen4-35B-A3B-GGUF"
    assert plan.style is MoveStyle.SYMLINK
    assert plan.src_model_dir == shared_blob_cache.root / "models--unsloth--Qwen4-35B-A3B-GGUF"
    assert plan.dest_model_dir == dest_root / "unsloth" / "Qwen4-35B-A3B-GGUF"
    assert not plan.is_repoint and not plan.target_existing

    blobs = [f for f in plan.files if f.kind == "blob"]
    links = [f for f in plan.files if f.kind == "link" and f.link_target]
    # the model has 4 snapshot entries over 4 distinct sha256 blobs
    assert len(blobs) == 4 and len(links) == 4
    for bf in blobs:
        assert bf.sha_kind == "sha256"
        assert bf.size > 0
        # source resolves to the hub-store real file (shared layout)
        assert Path(bf.src).resolve().parent.parent == scan.cache_root / "blobs"
        assert bf.dst.parent == plan.dest_model_dir / "blobs"
        assert bf.dst.name == Path(bf.src).name
    blob_dsts = {bf.dst for bf in blobs}
    blob_resolved = {d.resolve(): d for d in blob_dsts}
    for lf in links:
        assert lf.size == 0                       # req. 8: links cost zero bytes
        target = (lf.dst.parent / lf.link_target).resolve()
        assert target in blob_resolved            # the link lands on a planned local blob
        # relative text only — never absolute, never a cascade source
        assert not os.path.isabs(lf.link_target)
        rel_from_snaps = lf.dst.parent.relative_to(plan.dest_model_dir / "snapshots").parts
        if len(rel_from_snaps) == 1:   # snapshots/<commit>/<file>       → ../../blobs/…
            assert lf.link_target.startswith("../../blobs/")
        else:                           # snapshots/<commit>/Q8_0/<shard> → ../../../blobs/…
            assert lf.link_target.count("../") == 1 + len(rel_from_snaps)
    # req. 8: total counts every file to copy (blob bytes + refs/trees/meta);
    # the blob part alone must equal the distinct reachable content.
    assert plan.total_bytes == sum(f.size for f in plan.files)
    assert sum(bf.size for bf in blobs) == model.size_logical


def test_plan_covers_refs_trees_transport(shared_blob_cache, tmp_path):
    scan = scan_cache(shared_blob_cache.root)
    model = model_of(scan, "unsloth/Qwen4-35B-A3B-GGUF")
    plan = op.preflight_move(model, tmp_path / "cold", MoveStyle.PRUNE, scan)
    assert plan.total_bytes == sum(f.size for f in plan.files)
    kinds = {}
    for f in plan.files:
        kinds.setdefault(f.kind, []).append(f)
    assert any("refs/main" in str(f.dst) and f.src.read_text().strip() for f in kinds.get("ref", []))
    trees = [str(f.dst) for f in kinds.get("tree", [])]
    assert any(t.endswith(f"trees/{model.snapshots[0]}.json") for t in trees)
    meta = [f for f in kinds.get("meta", [])]
    assert any(str(f.dst).endswith(".transport.companion") for f in meta)


def test_plan_classic_model_uses_sha1_links(classic_cache, tmp_path):
    scan = scan_cache(classic_cache.root)
    model = model_of(scan, "acme/tiny-bert")
    plan = op.preflight_move(model, tmp_path / "cold", MoveStyle.SYMLINK, scan)
    blobs = [f for f in plan.files if f.kind == "blob"]
    links = [f for f in plan.files if f.kind == "link"]
    assert len(blobs) == 3 and len(links) == 3
    assert all(b.sha_kind == "sha1" for b in blobs)
    assert all(lf.link_target.startswith("../../blobs/") for lf in links)
    assert sum(b.size for b in blobs) == model.size_logical
    assert plan.total_bytes == sum(f.size for f in plan.files)


def test_plan_prune_lists_shared_blobs_kept(shared_blob_cache, tmp_path):
    scan = scan_cache(shared_blob_cache.root)
    qwen = model_of(scan, "unsloth/Qwen4-35B-A3B-GGUF")
    built = shared_blob_cache.model("unsloth/Qwen4-35B-A3B-GGUF")
    shared_id = built.blobs["Q8_0/Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf"]
    plan = op.preflight_move(qwen, tmp_path / "cold", MoveStyle.PRUNE, scan)
    kept_names = {p.name for p in plan.shared_blobs_kept}
    assert shared_id in kept_names           # refcount 2 → advisory keep
    assert len(kept_names) == 1              # the three private blobs are NOT in the list
    for p in plan.shared_blobs_kept:
        assert str(p).startswith(str(scan.cache_root / "blobs"))
    # SYMLINK style touches nothing → no keep-list needed (req. 9)
    plan2 = op.preflight_move(qwen, tmp_path / "cold2", MoveStyle.SYMLINK, scan)
    assert plan2.shared_blobs_kept == []


# --------------------------------------------------------------------------- #
# req. 4 — re-point planning
# --------------------------------------------------------------------------- #
def test_plan_repoint_external_symlink(external_model_cache, tmp_path):
    scan = scan_cache(external_model_cache.root)
    model = model_of(scan, "acme/moved-model")
    assert model.external_symlink
    new_dest = tmp_path / "elsewhere"
    plan = op.preflight_move(model, new_dest, MoveStyle.SYMLINK, scan)
    assert plan.is_repoint is True
    assert plan.files == []                  # no copy work planned (req. 4)
    assert plan.total_bytes > 0              # size estimate for the cross-FS gate
    assert plan.dest_model_dir == new_dest / "acme" / "moved-model"
    assert not plan.target_existing


def test_plan_repoint_same_path_is_blocked(external_model_cache, tmp_path):
    scan = scan_cache(external_model_cache.root)
    model = model_of(scan, "acme/moved-model")
    current_target = Path(os.path.realpath(model.path))   # …/cold/models--acme--moved-model
    # a hand-built entry whose *real* location IS the computed destination → same_path
    fake_dest_root = tmp_path / "fake-dest"
    target_dir = fake_dest_root / "acme" / "moved-model"
    target_dir.mkdir(parents=True)
    (target_dir / "marker").write_text("x")
    m2 = type(model)(repo_id="acme/moved-model")
    m2.path = target_dir                     # source == destination location
    with pytest.raises(op.MoveBlocked) as ei:
        op.preflight_move(m2, fake_dest_root, MoveStyle.SYMLINK, scan)
    assert ei.value.code == "same_path"


# --------------------------------------------------------------------------- #
# req. 5 — every MoveBlocked code
# --------------------------------------------------------------------------- #
def test_blocked_source_missing(shared_blob_cache, tmp_path):
    scan = scan_cache(shared_blob_cache.root)
    model = model_of(scan, "unsloth/bge-small-en-v1.5")
    ghost = type(model)(repo_id="acme/ghost")
    ghost.path = shared_blob_cache.root / "models--acme--ghost"
    with pytest.raises(op.MoveBlocked) as ei:
        op.preflight_move(ghost, tmp_path / "cold", MoveStyle.SYMLINK, scan)
    assert ei.value.code == "source_missing"


def test_blocked_read_only_source(shared_blob_cache, tmp_path):
    scan = scan_cache(shared_blob_cache.root)
    model = model_of(scan, "unsloth/bge-small-en-v1.5")
    table = MountTable(entries=[MountInfo(
        device="ro-dev", mountpoint=shared_blob_cache.root, fstype="ext4",
        options=("ro",), read_only=True,
    )])
    with pytest.raises(op.MoveBlocked) as ei:
        op.preflight_move(model, tmp_path / "cold", MoveStyle.SYMLINK, scan, mounts=table)
    assert ei.value.code == "read_only_source"


def test_blocked_dest_not_writable(shared_blob_cache, tmp_path):
    scan = scan_cache(shared_blob_cache.root)
    model = model_of(scan, "unsloth/bge-small-en-v1.5")
    dest_root = tmp_path / "cold"
    dest_root.mkdir()   # must exist so the writability probe lands on the ro mount
    table = MountTable(entries=[MountInfo(
        device="ro-dev", mountpoint=dest_root, fstype="ext4",
        options=("ro",), read_only=True,
    )])
    with pytest.raises(op.MoveBlocked) as ei:
        op.preflight_move(model, dest_root, MoveStyle.SYMLINK, scan, mounts=table)
    assert ei.value.code == "dest_not_writable"


def test_blocked_dest_not_a_directory(shared_blob_cache, tmp_path):
    scan = scan_cache(shared_blob_cache.root)
    model = model_of(scan, "unsloth/bge-small-en-v1.5")
    dest_file = tmp_path / "not-a-dir"
    dest_file.write_text("I am a file")
    with pytest.raises(op.MoveBlocked) as ei:
        op.preflight_move(model, dest_file, MoveStyle.SYMLINK, scan)
    assert ei.value.code == "dest_not_a_directory"


def test_blocked_dest_inside_source(shared_blob_cache, tmp_path):
    scan = scan_cache(shared_blob_cache.root)
    model = model_of(scan, "unsloth/bge-small-en-v1.5")
    inside = model.path / "inner-copy-target"   # exists → nearest-ancestor walk sees it
    with pytest.raises(op.MoveBlocked) as ei:
        op.preflight_move(model, inside, MoveStyle.SYMLINK, scan)
    assert ei.value.code == "dest_inside_source"


def test_blocked_dest_exists_and_overwrite(shared_blob_cache, tmp_path):
    scan = scan_cache(shared_blob_cache.root)
    model = model_of(scan, "unsloth/bge-small-en-v1.5")
    dest_model_dir = tmp_path / "cold" / "unsloth" / "bge-small-en-v1.5"
    # (a) non-empty destination → blocked unless overwrite
    dest_model_dir.mkdir(parents=True)
    (dest_model_dir / "old").write_text("x")
    with pytest.raises(op.MoveBlocked) as ei:
        op.preflight_move(model, tmp_path / "cold", MoveStyle.SYMLINK, scan)
    assert ei.value.code == "dest_exists"
    plan = op.preflight_move(model, tmp_path / "cold", MoveStyle.SYMLINK, scan,
                             overwrite=True)
    assert plan.target_existing is True
    # (b) empty destination → allowed without overwrite
    for junk in dest_model_dir.iterdir():
        junk.unlink()
    plan2 = op.preflight_move(model, tmp_path / "cold", MoveStyle.SYMLINK, scan)
    assert plan2.target_existing is True and not plan2.warnings


def test_blocked_insufficient_space_boundary(shared_blob_cache, tmp_path, monkeypatch):
    scan = scan_cache(shared_blob_cache.root)
    model = model_of(scan, "unsloth/bge-small-en-v1.5")
    dest_root = tmp_path / "cold"
    # plan once with real disk to learn total_bytes
    plan_ok = op.preflight_move(model, dest_root, MoveStyle.SYMLINK, scan)
    required = math.ceil(plan_ok.total_bytes * 1.05)

    fake_usage = lambda p: SimpleNamespace(free=required)          # boundary: exactly enough
    monkeypatch.setattr(op.shutil, "disk_usage", fake_usage)
    plan_edge = op.preflight_move(model, dest_root, MoveStyle.SYMLINK, scan)
    assert plan_edge.total_bytes == plan_ok.total_bytes            # same plan, gated pass

    fake_less = lambda p: SimpleNamespace(free=required - 1)       # one byte short → blocked
    monkeypatch.setattr(op.shutil, "disk_usage", fake_less)
    with pytest.raises(op.MoveBlocked) as ei:
        op.preflight_move(model, dest_root, MoveStyle.SYMLINK, scan)
    assert ei.value.code == "insufficient_space"
    assert not dest_root.exists()          # preflight is pure — nothing created


def test_blocked_no_files(tmp_path):
    root = tmp_path / "hub"
    root.mkdir()
    build_model(root, "acme", "empty-repo", {})   # refs + dirs but zero payload files
    scan = scan_cache(root)
    model = model_of(scan, "acme/empty-repo")
    with pytest.raises(op.MoveBlocked) as ei:
        op.preflight_move(model, tmp_path / "cold", MoveStyle.SYMLINK, scan)
    assert ei.value.code == "no_files"


def test_blocked_unsupported_style(shared_blob_cache, tmp_path):
    scan = scan_cache(shared_blob_cache.root)
    model = model_of(scan, "unsloth/bge-small-en-v1.5")
    with pytest.raises(op.MoveBlocked) as ei:
        op.preflight_move(model, tmp_path / "cold", "teleport", scan)
    assert ei.value.code == "unsupported"


def test_move_blocked_single_code_form():
    # the acceptance form: MoveBlocked("insufficient_space") carries code + default reason
    err = op.MoveBlocked("insufficient_space")
    assert err.code == "insufficient_space" and err.reason
    assert "insufficient_space" in str(err)
    # explicit (reason, code) pairs keep both verbatim (req. 5 order)
    err2 = op.MoveBlocked("destination already exists: /x/y", "dest_exists")
    assert err2.code == "dest_exists"
    assert err2.reason.startswith("destination already exists")


# --------------------------------------------------------------------------- #
# preflight purity + warnings (reqs. 2 last bullet, 7)
# --------------------------------------------------------------------------- #
def test_preflight_is_pure(shared_blob_cache, tmp_path):
    scan = scan_cache(shared_blob_cache.root)
    model = model_of(scan, "unsloth/bge-small-en-v1.5")
    dest_root = tmp_path / "cold"

    def snapshot_tree(root: Path) -> dict:
        out = {}
        for p in sorted(root.rglob("*"), key=str):
            try:
                out[str(p.relative_to(root))] = (p.is_dir(), os.lstat(p).st_size)
            except OSError:
                continue
        return out

    before_root = snapshot_tree(shared_blob_cache.root)
    op.preflight_move(model, dest_root, MoveStyle.PRUNE, scan)
    assert snapshot_tree(shared_blob_cache.root) == before_root   # cache untouched
    assert not dest_root.exists()              # req. 7: no directory creation either
    assert not (tmp_path / "cold" / "unsloth").exists()


def test_plan_warns_ref_without_snapshot_dir(classic_cache, tmp_path):
    scan = scan_cache(classic_cache.root)
    model = model_of(scan, "acme/tiny-bert")
    # a ref pointing at a commit that has no snapshot directory
    (model.path / "refs" / "weird").write_text("deadbeef" * 8 + "\n")
    plan = op.preflight_move(model, tmp_path / "cold", MoveStyle.SYMLINK, scan)
    assert any("no snapshot directory" in w for w in plan.warnings)
    # the ref itself is still kept (req. 2: keep the file, record a warning)
    assert any(f.kind == "ref" and f.dst.name == "weird" for f in plan.files)


def test_plan_skips_broken_snapshot_links(broken_cache, tmp_path):
    scan = scan_cache(broken_cache.root)
    model = model_of(scan, "acme/broken-links")
    dest_root = tmp_path / "cold"
    plan = op.preflight_move(model, dest_root, MoveStyle.SYMLINK, scan)
    assert any("broken link" in w for w in plan.warnings)
    # healthy entries still planned; the dangling one never becomes a destination link
    dst_links = [f for f in plan.files if f.kind == "link"]
    assert all(Path(f.dst).name != "missing.safetensors" for f in dst_links)
    assert len(dst_links) == 2


# --------------------------------------------------------------------------- #
# ADL-34 — destination filesystems without POSIX symlinks
# --------------------------------------------------------------------------- #
def test_plan_ntfs_materializes_snapshots(shared_blob_cache, tmp_path):
    scan = scan_cache(shared_blob_cache.root)
    model = model_of(scan, "unsloth/Qwen4-35B-A3B-GGUF")
    dest_root = tmp_path / "usbdisk"
    table = MountTable(entries=[MountInfo(
        device="/dev/fuse", mountpoint=dest_root, fstype="fuseblk",
        options=("rw",), read_only=False,
    )])
    plan = op.preflight_move(model, dest_root, MoveStyle.SYMLINK, scan, mounts=table)
    assert any("cannot store symlinks" in w for w in plan.warnings)
    assert not [f for f in plan.files if f.kind == "blob"]        # blobs/ omitted entirely
    snaps = [f for f in plan.files if "/snapshots/" in str(f.dst)]
    assert len(snaps) == 4
    for f in snaps:
        assert f.kind == "meta" and f.link_target is None and f.size > 0
    # no storage doubling: the materialized snapshot copies equal the distinct content…
    assert sum(f.size for f in snaps) == model.size_logical
    # …and total = every planned file (req. 8 includes refs/trees/meta)
    assert plan.total_bytes == sum(f.size for f in plan.files)


def test_plan_style_string_normalized(shared_blob_cache, tmp_path):
    scan = scan_cache(shared_blob_cache.root)
    model = model_of(scan, "unsloth/bge-small-en-v1.5")
    plan = op.preflight_move(model, tmp_path / "cold", "prune", scan)
    assert plan.style is MoveStyle.PRUNE
