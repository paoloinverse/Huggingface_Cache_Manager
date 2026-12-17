"""SP-08 acceptance tests — move *execution* (offscreen-safe, fully synthetic caches).

Covers the subplan test plan: symlink-style end-to-end (+ rescan COMPLETE/COLD),
prune style with shared + exclusive blobs, rollback on an injected ``OSError``
inside ``shutil.copyfileobj``, mid-copy cancellation, hash-verification
rollback, re-point flow (no data copied), journal recovery, the commit-phase
``os.symlink`` fault injection, NTFS materialization and the sequential
shared-blob batch.  Every destructive assertion runs on ``tmp_path`` fixtures —
the live cache is never touched (ADL-6).
"""
from __future__ import annotations

import hashlib
import os
import shutil
import stat as _stat_mod
import time
from pathlib import Path

import pytest

import hf_analyst.operations as op
from hf_analyst.config import Config
from hf_analyst.models import (
    CacheState,
    Cancelled,
    MountInfo,
    MoveStyle,
    StorageTier,
)
from hf_analyst.scanner import MountTable, scan_cache
from hf_analyst.workers import CancelToken
from tests.conftest import link_hops, sha256_of

QWEN = "unsloth/Qwen4-35B-A3B-GGUF"
SHARED_KEY = "Q8_0/Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf"
SHARED_BYTES = b"SHARED-WEIGHT-BLOCK-" * 64


def model_of(scan, repo_id: str):
    for m in scan.models:
        if m.repo_id == repo_id:
            return m
    raise KeyError(repo_id)


def hash_tree(root: Path) -> dict:
    """ rel → kind+content fingerprint of a whole tree (source-untouched proofs)."""
    out = {}
    for p in sorted(root.rglob("*"), key=str):
        rel = str(p.relative_to(root))
        st = os.lstat(p)
        if _stat_mod.S_ISLNK(st.st_mode):
            out[rel] = ("link", os.readlink(p))
        elif _stat_mod.S_ISDIR(st.st_mode):
            out[rel] = ("dir",)
        else:
            out[rel] = ("file", st.st_size, sha256_of(p.read_bytes()))
    return out


def age_locks(cache_root: Path, hours: float = 48.0) -> None:
    """Make every ``*.lock`` under ``cache_root/.locks`` old.

    ADL-19: a lock only fuels PARTIAL while it is *active* (held) or fresh
    (<60 s).  Fixture locks are created moments ago, so before asserting
    COMPLETE states the rescan must see them as the stale leftovers of finished
    downloads they really are — exactly like the live cache's 27 idle locks.
    """
    cutoff = time.time() - hours * 3600.0
    locks_dir = cache_root / ".locks"
    if not locks_dir.is_dir():
        return
    for p in sorted(locks_dir.rglob("*.lock"), key=str):
        try:
            os.utime(p, (cutoff, cutoff))
        except OSError:  # pragma: no cover - vanished lock
            pass


def snapshot_entries(dest_model_dir: Path) -> list[Path]:
    """All non-directory entries under ``snapshots/`` (lstat-based, symlinks included)."""
    snaps = dest_model_dir / "snapshots"
    out = []
    for p in sorted(snaps.rglob("*"), key=str):
        try:
            if not _stat_mod.S_ISDIR(os.lstat(p).st_mode):
                out.append(p)
        except OSError:  # pragma: no cover - vanished entry
            continue
    return out


# --------------------------------------------------------------------------- #
# acceptance: Move & Symlink end-to-end on the shared-blob cascade fixture
# --------------------------------------------------------------------------- #
def test_symlink_style_end_to_end(shared_blob_cache, tmp_path):
    root = shared_blob_cache.root
    cfg = Config()
    dest_root = tmp_path / "cold"
    dest_root.mkdir()
    cfg.cold_storage_path = str(dest_root)

    scan = scan_cache(root, cfg)
    model = model_of(scan, QWEN)
    plan = op.preflight_move(model, dest_root, MoveStyle.SYMLINK, scan, cfg)
    result = op.execute_move(plan)

    dest = Path(plan.dest_model_dir)
    # -- destination is a flattened, self-contained HF model dir ----------------#
    assert (dest / "refs" / "main").is_file()
    blobs = sorted((dest / "blobs").iterdir())
    assert len(blobs) == 4
    for b in blobs:
        assert b.is_file() and not b.is_symlink(), "destination blobs must be real files"
    entries = snapshot_entries(dest)
    assert len(entries) == 4
    for e in entries:
        assert e.is_symlink()
        assert link_hops(e) == 1, f"{e} must be a clean 1-hop link, not a cascade"
        assert e.resolve().parent == dest / "blobs"
        assert os.path.relpath(e.resolve(), start=e.parent).count("../") >= 2
    # trees/ + .transport.* copied verbatim (test-plan item)
    assert (dest / "trees" / f"{model.snapshots[0]}.json").read_bytes() == \
           (model.path / "trees" / f"{model.snapshots[0]}.json").read_bytes()
    assert (dest / ".transport.companion").read_text() == "1\n"
    # -- no journal left behind (req. 2/10g) -------------------------------------#
    assert not (dest / op.JOURNAL_NAME).exists()
    # -- the cache entry is now a single absolute-target directory symlink -------#
    src_link = root / f"models--{QWEN.replace('/', '--')}"
    assert src_link.is_symlink()
    assert os.readlink(src_link) == str(dest)
    assert not list(root.glob("*.hfmove-*")), "no swap artefacts may survive"
    # -- shared-blob store untouched by SYMLINK style (req. 9) --------------------#
    shared_id = shared_blob_cache.model(QWEN).blobs[SHARED_KEY]
    sidecar = root / "blobs" / shared_id[:2] / f"{shared_id}.refs"
    assert len(sidecar.read_text().splitlines()) == 2
    assert (root / ".locks" / src_link.name).is_dir()   # lock bookkeeping not removed here
    # -- result fields -------------------------------------------------------------#
    assert result.style is MoveStyle.SYMLINK
    assert result.moved_bytes == plan.total_bytes > 0
    assert result.files_copied == len(plan.files)
    assert result.dest_model_dir == dest and result.duration_s >= 0.0
    # -- acceptance: rescan still says COMPLETE, tier COLD --------------------------#
    age_locks(root)   # fixture locks are fresh; idle+old is what a healthy cache shows
    scan2 = scan_cache(root, cfg)
    moved = model_of(scan2, QWEN)
    assert moved.state is CacheState.COMPLETE, moved.problems
    assert moved.storage_tier is StorageTier.COLD
    assert moved.external_symlink is True
    for e in moved.files:
        assert e.chain is not None and e.chain.hop_count == 1, "cascades must be gone"


# --------------------------------------------------------------------------- #
# acceptance: Prune & Move with shared + exclusive blobs
# --------------------------------------------------------------------------- #
def test_prune_style_shared_and_exclusive(shared_blob_cache, tmp_path):
    root = shared_blob_cache.root
    built_qwen = shared_blob_cache.model(QWEN)
    built_nokeep = shared_blob_cache.model("nokeepai/Qwen4-35B-A3B-Unbound-GGUF")
    dest_root = tmp_path / "cold"
    dest_root.mkdir()

    scan = scan_cache(root)
    qwen = model_of(scan, QWEN)
    plan = op.preflight_move(qwen, dest_root, MoveStyle.PRUNE, scan)
    result = op.execute_move(plan)

    shared_id = built_qwen.blobs[SHARED_KEY]
    hub_dir = root / "blobs" / shared_id[:2]
    # -- shared blob survives; sidecar loses only the moved model's line ----------#
    assert (hub_dir / shared_id).is_file()
    lines = (hub_dir / f"{shared_id}.refs").read_text().splitlines()
    assert len(lines) == 1 and "nokeepai" in lines[0]
    # -- exclusive blobs removed from the hub store, sidecars too ------------------#
    for rel, blob_id in built_qwen.blobs.items():
        if rel == SHARED_KEY:
            continue
        gone = root / "blobs" / blob_id[:2] / blob_id
        assert not gone.exists(), f"exclusive blob {rel} should be pruned"
        assert not Path(str(gone) + ".refs").exists()
    # -- source dir + its lock bookkeeping are gone --------------------------------#
    qwen_dir = root / built_qwen.dirname
    assert not qwen_dir.exists()
    assert not (root / ".locks" / built_qwen.dirname).exists()
    assert result.style is MoveStyle.PRUNE and result.moved_bytes == plan.total_bytes
    # -- destination holds the flattened model --------------------------------------#
    dest = Path(plan.dest_model_dir)
    for e in snapshot_entries(dest):
        assert link_hops(e) == 1 and e.is_file()
    assert (dest / "blobs" / shared_id).is_file()
    assert not (dest / op.JOURNAL_NAME).exists()
    # -- the other model is untouched and still COMPLETE -----------------------------#
    age_locks(root)   # nokeep carries a fresh fixture lock → stale it (ADL-19)
    scan2 = scan_cache(root)
    remaining = {m.repo_id for m in scan2.models}
    assert QWEN not in remaining
    nokeep = model_of(scan2, "nokeepai/Qwen4-35B-A3B-Unbound-GGUF")
    assert nokeep.state is CacheState.COMPLETE, nokeep.problems
    # (the shared blob id is the same for both models — that IS the sharing)
    assert shared_id in {b.path.name for b in scan2.hub_blobs}


def test_sequential_batch_of_two_models_sharing_one_blob(shared_blob_cache, tmp_path):
    """Risk note: two models sharing a blob moved in one operation — the second
    plan executes against refcounts recomputed at its own commit time."""
    root = shared_blob_cache.root
    built_qwen = shared_blob_cache.model(QWEN)
    dest_root = tmp_path / "cold"
    dest_root.mkdir()
    scan = scan_cache(root)
    shared_id = built_qwen.blobs[SHARED_KEY]
    hub_blob = root / "blobs" / shared_id[:2] / shared_id
    sidecar = Path(str(hub_blob) + ".refs")

    qwen = model_of(scan, QWEN)
    p1 = op.preflight_move(qwen, dest_root, MoveStyle.PRUNE, scan)
    op.execute_move(p1)
    assert hub_blob.is_file() and len(sidecar.read_text().splitlines()) == 1

    nokeep = model_of(scan, "nokeepai/Qwen4-35B-A3B-Unbound-GGUF")
    p2 = op.preflight_move(nokeep, dest_root / "second", MoveStyle.PRUNE, scan)
    # note: the second destination differs so both models can coexist
    op.execute_move(p2)
    assert not hub_blob.exists()          # last referrer gone → blob pruned
    assert not sidecar.exists()
    for p in (p1, p2):
        copy = Path(p.dest_model_dir) / "blobs" / shared_id
        assert copy.is_file() and sha256_of(copy.read_bytes()) == sha256_of(SHARED_BYTES)


# --------------------------------------------------------------------------- #
# acceptance: fault injection — OSError mid-copy rolls everything back
# --------------------------------------------------------------------------- #
def test_rollback_on_injected_copy_error(classic_cache, tmp_path, monkeypatch):
    root = classic_cache.root
    scan = scan_cache(root)
    model = model_of(scan, "acme/tiny-bert")
    dest_root = tmp_path / "cold"
    plan = op.preflight_move(model, dest_root, MoveStyle.SYMLINK, scan)
    before = hash_tree(model.path)

    def faulty(src, dst, length=0):
        chunk = src.read(length or 64)
        if chunk:
            dst.write(chunk[:8])          # N bytes land, then the "disk" dies
        raise OSError("simulated disk failure after 8 bytes")

    monkeypatch.setattr(op.shutil, "copyfileobj", faulty)
    with pytest.raises(op.MoveFailed) as ei:
        op.execute_move(plan)
    assert ei.value.rolled_back is True
    assert isinstance(ei.value.cause, OSError) and "simulated disk failure" in str(ei.value.cause)
    # destination removed entirely; source byte-identical (hash tree)
    assert not Path(plan.dest_model_dir).exists()
    assert hash_tree(model.path) == before
    assert list(root.glob("*.hfmove-*")) == []


def test_cancel_mid_copy_leaves_source_untouched(classic_cache, tmp_path):
    root = classic_cache.root
    scan = scan_cache(root)
    model = model_of(scan, "acme/tiny-bert")
    dest_root = tmp_path / "cold"
    plan = op.preflight_move(model, dest_root, MoveStyle.SYMLINK, scan)
    before = hash_tree(model.path)

    token = CancelToken()
    calls = {"n": 0}

    def progress(done, total, message):
        calls["n"] += 1
        if calls["n"] == 2:            # cancel right after the copy really started
            token.cancel()

    with pytest.raises(Cancelled):
        op.execute_move(plan, progress=progress, cancel=token)
    assert calls["n"] >= 1
    assert not Path(plan.dest_model_dir).exists()   # partial dest rolled back
    assert hash_tree(model.path) == before          # source byte-identical
    assert list(root.glob("*.hfmove-*")) == []


def test_verify_hash_mismatch_rolls_back(classic_cache, tmp_path, monkeypatch):
    root = classic_cache.root
    scan = scan_cache(root)
    model = model_of(scan, "acme/tiny-bert")
    plan = op.preflight_move(model, tmp_path / "cold", MoveStyle.SYMLINK, scan)
    before = hash_tree(model.path)

    real_copy_file = op._copy_file

    def corrupting(src, dst, **kw):
        n = real_copy_file(src, dst, **kw)   # same size — only content is wrong
        d = Path(dst)
        if d.parent.name == "blobs":
            data = bytearray(d.read_bytes())
            data[0] ^= 0xFF                  # flip bits without changing the length
            d.write_bytes(bytes(data))
        return n

    monkeypatch.setattr(op, "_copy_file", corrupting)
    with pytest.raises(op.MoveFailed) as ei:
        op.execute_move(plan, verify="hash")
    assert isinstance(ei.value.cause, op.MoveVerificationError)
    assert any("hash mismatch" in p for p in ei.value.cause.problems)
    assert not Path(plan.dest_model_dir).exists()
    assert hash_tree(model.path) == before


def test_verify_hash_mode_passes_on_clean_copy(classic_cache, tmp_path):
    root = classic_cache.root
    scan = scan_cache(root)
    model = model_of(scan, "acme/tiny-gpt")   # sha1-named classic blobs
    plan = op.preflight_move(model, tmp_path / "cold", MoveStyle.SYMLINK, scan)
    result = op.execute_move(plan, verify="hash")
    assert result.files_copied == len(plan.files)
    for b in (Path(plan.dest_model_dir) / "blobs").iterdir():
        algo = hashlib.sha256 if op._sha_kind(b.name) == "sha256" else hashlib.sha1
        assert algo(b.read_bytes()).hexdigest() == b.name.lower()


# --------------------------------------------------------------------------- #
# acceptance: re-point flow (external_model_cache fixture)
# --------------------------------------------------------------------------- #
def test_repoint_moves_target_and_updates_symlink(external_model_cache, tmp_path,
                                                  monkeypatch):
    root = external_model_cache.root
    link = root / "models--acme--moved-model"
    old_target = Path(os.path.realpath(link))
    assert link.is_symlink() and old_target.is_dir()
    before_files = sorted(p.name for p in (old_target / "blobs").iterdir())

    def no_copying(*a, **k):   # a re-point on one filesystem must copy zero bytes
        raise AssertionError("re-point must not stream-copy anything")

    monkeypatch.setattr(op.shutil, "copyfileobj", no_copying)

    scan = scan_cache(root)
    model = model_of(scan, "acme/moved-model")
    new_dest_root = tmp_path / "elsewhere"
    plan = op.preflight_move(model, new_dest_root, MoveStyle.SYMLINK, scan)
    assert plan.is_repoint is True
    result = op.execute_move(plan)

    dest = Path(plan.dest_model_dir)
    assert dest == new_dest_root / "acme" / "moved-model"
    assert os.readlink(link) == str(dest) and link.is_symlink()
    assert not old_target.exists()                  # target dir was MOVED, not copied
    assert sorted(p.name for p in (dest / "blobs").iterdir()) == before_files
    for e in snapshot_entries(dest):
        assert link_hops(e) == 1 and e.is_file()
    assert result.dest_model_dir == dest
    # still COMPLETE + external after the re-point (external fixture carries no locks)
    age_locks(root)
    scan2 = scan_cache(root)
    moved = model_of(scan2, "acme/moved-model")
    assert moved.state is CacheState.COMPLETE and moved.external_symlink


# --------------------------------------------------------------------------- #
# req. 12 — journal recovery
# --------------------------------------------------------------------------- #
def test_recover_journal_cleans_half_copied_dest(tmp_path):
    cache = tmp_path / "hub";
    cache.mkdir()
    dest_root = tmp_path / "dest"
    jdir = dest_root / "acme" / "x"
    jdir.mkdir(parents=True)
    (jdir / "blobs").mkdir()
    (jdir / "blobs" / "deadbeef").write_bytes(b"partial")
    op.write_journal(jdir, {
        "state": "copying", "repo_id": "acme/x",
        "src_model_dir": str(cache / "models--acme--x"),
        "dest_model_dir": str(jdir),
    })
    actions = op.recover_journal(cache, dest_root)
    assert any(a["action"] == "removed_partial_dest" for a in actions)
    assert not jdir.exists()


def test_recover_journal_removes_old_dir_next_to_symlink(tmp_path):
    cache = tmp_path / "hub";
    cache.mkdir()
    dest_root = tmp_path / "dest"
    target = dest_root / "acme" / "x"
    target.mkdir(parents=True)
    link = cache / "models--acme--x"
    os.symlink(str(target), link)
    old = cache / "models--acme--x.hfmove-old-12345"
    old.mkdir()
    (old / "leftover").write_text("stale copy")
    actions = op.recover_journal(cache, dest_root)
    assert any(a["action"] == "removed_old_dir" and a["path"] == str(old) for a in actions)
    assert not old.exists()
    assert link.is_symlink() and link.resolve() == target


def test_recover_journal_restores_uncommitted_source(tmp_path):
    cache = tmp_path / "hub";
    cache.mkdir()
    original = cache / "models--acme--y"
    original.mkdir()
    (original / "config.json").write_text("{}")
    old = cache / "models--acme--y.hfmove-old-999"
    os.rename(original, old)            # checkpoint A happened; B never did
    actions = op.recover_journal(cache, tmp_path / "dest")
    assert any(a["action"] == "restored_source_dir" for a in actions)
    assert (original / "config.json").is_file()
    assert not old.exists()


def test_recover_journal_keeps_committed_dest_and_preexisting_content(tmp_path):
    cache = tmp_path / "hub";
    cache.mkdir()
    dest_root = tmp_path / "dest"
    # (a) committed: cache symlink resolves to the journal's destination
    jdir = dest_root / "b" / "y"
    jdir.mkdir(parents=True)
    link = cache / "models--b--y"
    os.symlink(str(jdir), link)
    op.write_journal(jdir, {"state": "copying", "repo_id": "b/y",
                            "src_model_dir": str(cache / "models--b--y"),
                            "dest_model_dir": str(jdir)})
    # (b) pre-existing user content: journal says so → never destroyed
    jdir2 = dest_root / "c" / "z"
    jdir2.mkdir(parents=True)
    (jdir2 / "user-file.txt").write_text("mine")
    op.write_journal(jdir2, {"state": "copying", "repo_id": "c/z",
                             "src_model_dir": str(cache / "models--c--z"),
                             "dest_model_dir": str(jdir2),
                             "dest_existed_before": True})
    actions = op.recover_journal(cache, dest_root)
    kinds = {a["action"] for a in actions}
    assert "removed_journal_after_commit" in kinds
    assert "kept_partial_dest_preexisting" in kinds
    assert (jdir2 / "user-file.txt").is_file()      # content survives
    assert not op.read_journal(jdir) and not op.read_journal(jdir2)


# --------------------------------------------------------------------------- #
# test plan: os.symlink failing once during the COMMIT phase → undo
# --------------------------------------------------------------------------- #
def test_symlink_failure_at_commit_restores_source(classic_cache, tmp_path, monkeypatch):
    root = classic_cache.root
    scan = scan_cache(root)
    model = model_of(scan, "acme/tiny-bert")
    src_dir = Path(model.path)
    before_files = sorted(p.name for p in (src_dir / "blobs").iterdir())
    plan = op.preflight_move(src_dir.parent, MoveStyle.SYMLINK, scan) if False else \
        op.preflight_move(model, tmp_path / "cold", MoveStyle.SYMLINK, scan)
    n_links = sum(1 for f in plan.files if f.kind == "link" and f.link_target)

    real_symlink = os.symlink
    calls = {"n": 0}

    def flaky(a, b, *args, **kw):
        calls["n"] += 1
        if calls["n"] == n_links + 1:      # the temp link of _swap_symlink (checkpoint B)
            raise OSError("symlink farm collapsed")
        return real_symlink(a, b, *args, **kw)

    monkeypatch.setattr(os, "symlink", flaky)
    with pytest.raises(op.MoveFailed) as ei:
        op.execute_move(plan)
    assert ei.value.rolled_back is True
    # source restored as a REAL directory with its original blobs
    assert src_dir.is_dir() and not src_dir.is_symlink()
    assert sorted(p.name for p in (src_dir / "blobs").iterdir()) == before_files
    assert link_hops(src_dir / "snapshots" / model.snapshots[0] / "config.json") == 1
    # no swap artefacts left behind
    assert not list(root.glob("*.hfmove-*"))


# --------------------------------------------------------------------------- #
# misc test-plan items: empty refs/, NTFS materialization, layout details
# --------------------------------------------------------------------------- #
def test_empty_refs_tolerated(classic_cache, tmp_path):
    root = classic_cache.root
    scan = scan_cache(root)
    model = model_of(scan, "acme/tiny-bert")
    (model.path / "refs" / "main").unlink()
    scan2 = scan_cache(root)
    plan = op.preflight_move(model_of(scan2, "acme/tiny-bert"), tmp_path / "cold",
                             MoveStyle.SYMLINK, scan2)
    assert not any(f.kind == "ref" for f in plan.files)
    result = op.execute_move(plan)
    dest = Path(plan.dest_model_dir)
    assert not (dest / "refs" / "main").exists()
    assert len(snapshot_entries(dest)) == 3
    assert all(link_hops(e) == 1 for e in snapshot_entries(dest))


def test_ntfs_destination_materializes_real_copies(shared_blob_cache, tmp_path):
    root = shared_blob_cache.root
    dest_root = tmp_path / "usbdisk"
    table = MountTable(entries=[MountInfo(
        device="/dev/fuse", mountpoint=dest_root, fstype="fuseblk",
        options=("rw",), read_only=False,
    )])
    scan = scan_cache(root)
    model = model_of(scan, QWEN)
    plan = op.preflight_move(model, dest_root, MoveStyle.SYMLINK, scan, mounts=table)
    result = op.execute_move(plan)   # execute never consults mounts — plan decided the layout
    assert result.warnings or any("cannot store symlinks" in w for w in plan.warnings)
    dest = Path(plan.dest_model_dir)
    assert not (dest / "blobs").exists()          # blobs omitted entirely on NTFS-family
    entries = snapshot_entries(dest)
    assert len(entries) == 4
    for e in entries:
        assert not e.is_symlink(), "no symlinks may exist inside an NTFS destination"
        assert e.is_file()
    # content is right: the shared shard matches the original bytes
    shard = dest / "snapshots" / model.snapshots[0] / "Q8_0" \
            / "Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf"
    assert sha256_of(shard.read_bytes()) == sha256_of(SHARED_BYTES)
    # cache entry still swapped to a symlink (it lives on the SOURCE filesystem)
    link = root / f"models--{QWEN.replace('/', '--')}"
    assert link.is_symlink() and os.readlink(link) == str(dest)


def test_materialize_mode_flattens_live_cascade_to_one_hop(shared_blob_cache, tmp_path):
    """The core promise: what was a 2-hop cascade in the cache is one local hop at dest."""
    root = shared_blob_cache.root
    scan = scan_cache(root)
    model = model_of(scan, QWEN)
    shard_rel = "Q8_0/Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf"
    assert link_hops(model.path / "snapshots" / model.snapshots[0] / shard_rel) == 2
    plan = op.preflight_move(model, tmp_path / "cold", MoveStyle.SYMLINK, scan)
    op.execute_move(plan)
    dest_shard = Path(plan.dest_model_dir) / "snapshots" / model.snapshots[0] / shard_rel
    assert link_hops(dest_shard) == 1
    shared_id = shared_blob_cache.model(QWEN).blobs[SHARED_KEY]
    local_blob = (Path(plan.dest_model_dir) / "blobs" / shared_id)
    assert os.readlink(dest_shard) == f"../../../blobs/{shared_id}"
    assert sha256_of(local_blob.read_bytes()) == sha256_of(SHARED_BYTES)


def test_execute_without_plan_raises_value_error():
    with pytest.raises(ValueError):
        op.execute_move(op.MovePlan())
