"""SP-09 acceptance tests — delete engine (synthetic caches only, offscreen-safe).

Covers the subplan test plan: plan for a normal model, shared-blob plans (one of
two → kept; both → orphan removed), external-symlink actions, orphan hub blob
GC (incl. ``.incomplete`` protection), read-only block, path-outside-cache
guard, partial failure collection, ``.locks`` cleanup, idempotent second
delete, the ``confirmed`` gate and a read-only ``plan_delete`` on the live
cache.  Every destructive assertion runs on ``tmp_path`` fixtures (ADL-6).
"""
from __future__ import annotations

import os
import stat as _stat_mod
import time
from pathlib import Path

import pytest

import hf_analyst.operations as op
from hf_analyst.models import CacheState, ModelEntry, MountInfo
from hf_analyst.scanner import MountTable, build_blob_index, scan_cache
from hf_analyst.workers import CancelToken
from tests.conftest import sha256_of

QWEN = "unsloth/Qwen4-35B-A3B-GGUF"
NOKEEP = "nokeepai/Qwen4-35B-A3B-Unbound-GGUF"
BGE = "unsloth/bge-small-en-v1.5"


def model_of(scan, repo_id: str) -> ModelEntry:
    for m in scan.models:
        if m.repo_id == repo_id:
            return m
    raise KeyError(repo_id)


def hash_tree(root: Path) -> dict:
    """rel → kind+content fingerprint of a whole tree (nothing-touched proofs)."""
    out: dict[str, tuple] = {}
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
    """Make every ``*.lock`` under ``cache_root/.locks`` old (ADL-19)."""
    cutoff = time.time() - hours * 3600.0
    locks_dir = cache_root / ".locks"
    if not locks_dir.is_dir():
        return
    for p in sorted(locks_dir.rglob("*.lock"), key=str):
        try:
            os.utime(p, (cutoff, cutoff))
        except OSError:  # pragma: no cover
            pass


def _hub_blob(cache_root: Path, data: bytes) -> Path:
    """Write one hub-store blob ``blobs/<xx>/<sha256>`` (+ marker), no sidecars."""
    sha = sha256_of(data)
    blob = cache_root / "blobs" / sha[:2] / sha
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(data)
    marker = cache_root / "blobs" / ".huggingface-shared-blobs"
    if not marker.exists():
        marker.write_text("1\n")
    return blob


def _hub_blob_unique(cache_root: Path, data: bytes) -> tuple[Path, int]:
    """An orphan hub blob whose ``<xx>`` dir is fresh (so it empties on GC)."""
    for i in range(64):
        payload = data + bytes([i])
        sha = sha256_of(payload)
        if not (cache_root / "blobs" / sha[:2]).exists():
            return _hub_blob(cache_root, payload), len(payload)
    raise AssertionError("no free <xx> prefix")  # pragma: no cover


# --------------------------------------------------------------------------- #
# plan_delete — normal model (classic layout)
# --------------------------------------------------------------------------- #
def test_plan_delete_normal_model_is_pure_and_counts_exclusive(classic_cache):
    root = classic_cache.root
    before = hash_tree(root)
    scan = scan_cache(root)
    bert = model_of(scan, "acme/tiny-bert")

    plan = op.plan_delete([bert])

    assert hash_tree(root) == before            # req. 2: plan_delete deletes NOTHING
    assert plan.cache_root == root
    assert len(plan.entries) == 1
    e = plan.entries[0]
    assert e.action == "delete_dir"
    assert e.target == bert.path
    assert e.bytes_freed == bert.size_exclusive == bert.size_logical
    assert plan.bytes_freed == e.bytes_freed
    assert plan.orphan_blobs == []
    assert plan.kept_shared_blobs == []
    assert plan.refs_to_rewrite == []
    assert plan.locks_to_remove == []


def test_plan_delete_include_target_defaults_and_lock_dirs(shared_blob_cache):
    root = shared_blob_cache.root
    scan = scan_cache(root)
    qwen = model_of(scan, QWEN)
    nokeep = model_of(scan, NOKEEP)

    plan = op.plan_delete([qwen])
    # model-owned lock dir listed, nothing else
    assert plan.locks_to_remove == [root / ".locks" / "models--unsloth--Qwen4-35B-A3B-GGUF"]
    # shared blob kept + .refs sidecar listed for rewrite; exclusive hub blobs are orphans
    shared_id = qwen.shared_blobs[0]
    shared_blob = root / "blobs" / shared_id[:2] / shared_id
    assert shared_blob in plan.kept_shared_blobs
    assert Path(str(shared_blob) + ".refs") in plan.refs_to_rewrite
    assert shared_blob not in plan.orphan_blobs
    assert plan.orphan_blobs == sorted(
        (p for p in plan.orphan_blobs if p.name != shared_id), key=str
    )
    # bytes: exclusive part only — the shared blob's bytes are NOT freed
    assert plan.bytes_freed == qwen.size_exclusive == qwen.size_logical - qwen.size_shared
    assert nokeep.repo_id not in [e.model.repo_id for e in plan.entries]


def test_plan_delete_both_shared_models_counts_orphan_once(shared_blob_cache):
    root = shared_blob_cache.root
    scan = scan_cache(root)
    qwen = model_of(scan, QWEN)
    nokeep = model_of(scan, NOKEEP)
    shared_id = qwen.shared_blobs[0]
    shared_blob = root / "blobs" / shared_id[:2] / shared_id
    shared_size = shared_blob.stat().st_size

    plan = op.plan_delete([qwen, nokeep])

    assert shared_blob in plan.orphan_blobs      # every referrer is in this plan
    assert plan.kept_shared_blobs == []
    assert plan.refs_to_rewrite == []
    # freed = both exclusives + the shared blob exactly once
    assert plan.bytes_freed == (
        qwen.size_exclusive + nokeep.size_exclusive + shared_size
    )
    # orphan attributed to the LAST referrer in plan order
    assert plan.entries[0].bytes_freed == qwen.size_exclusive
    assert plan.entries[1].bytes_freed == nokeep.size_exclusive + shared_size
    # total equals the logical sum minus the once-counted shared blob
    assert plan.bytes_freed == qwen.size_logical + nokeep.size_logical - shared_size


# --------------------------------------------------------------------------- #
# external symlink model — both actions
# --------------------------------------------------------------------------- #
def test_plan_delete_external_symlink_actions(external_model_cache):
    root = external_model_cache.root
    scan = scan_cache(root)
    moved = model_of(scan, "acme/moved-model")
    assert moved.external_symlink is True
    target = moved.real_path

    plan = op.plan_delete([moved])                       # default: unlink only
    e = plan.entries[0]
    assert e.action == "unlink_only"
    assert e.target == target
    assert e.bytes_freed == 0
    assert plan.bytes_freed == 0

    plan_t = op.plan_delete([moved], include_target=True)
    et = plan_t.entries[0]
    assert et.action == "unlink_and_target"
    assert et.target == target
    assert et.bytes_freed == moved.size_logical > 0
    assert plan_t.bytes_freed == et.bytes_freed

    # per-model dialog choice via delete_targets
    plan_d = op.plan_delete([moved], delete_targets={moved.repo_id})
    assert plan_d.entries[0].action == "unlink_and_target"


def test_unlink_only_removes_symlink_target_intact(external_model_cache):
    root = external_model_cache.root
    scan = scan_cache(root)
    moved = model_of(scan, "acme/moved-model")
    target = moved.real_path
    target_before = hash_tree(target)

    plan = op.plan_delete([moved])
    res = op.execute_delete(plan, confirmed=True)

    assert res.deleted_models == ["acme/moved-model"]
    assert res.errors == []
    assert res.freed_bytes == 0
    assert res.removed_blobs == []
    assert not os.path.lexists(root / "models--acme--moved-model")
    assert target.is_dir()
    assert hash_tree(target) == target_before       # the target dir is untouched


def test_unlink_and_target_removes_both(external_model_cache):
    root = external_model_cache.root
    scan = scan_cache(root)
    moved = model_of(scan, "acme/moved-model")
    target = moved.real_path
    expected = sum(
        os.lstat(p).st_size for p in (target / "blobs").iterdir()
        if not p.is_symlink() and p.is_file()
    )

    plan = op.plan_delete([moved], include_target=True)
    res = op.execute_delete(plan, confirmed=True)

    assert res.deleted_models == ["acme/moved-model"]
    assert res.errors == []
    assert not os.path.lexists(root / "models--acme--moved-model")
    assert not target.exists() and not target.is_symlink()
    assert res.freed_bytes == expected == plan.bytes_freed


def test_unlink_only_on_dangling_symlink_target(tmp_path):
    """Risk note: a dangling target (disconnected drive) must not stop unlink_only."""
    root = tmp_path / "hub"
    root.mkdir()
    gone = tmp_path / "unplugged" / "models--acme--ghost"
    link = root / "models--acme--ghost"
    os.symlink(gone, link)                          # target does not exist
    m = ModelEntry(repo_id="acme/ghost", path=link, real_path=gone,
                   external_symlink=True)
    m.size_logical = 1234

    plan = op.plan_delete([m])
    assert plan.entries[0].action == "unlink_only"
    res = op.execute_delete(plan, confirmed=True)

    assert res.deleted_models == ["acme/ghost"]
    assert res.errors == []
    assert not os.path.lexists(link)

    # unlink_and_target on the same dangling link: symlink gone, target warning
    os.symlink(gone, link)
    plan2 = op.plan_delete([m], include_target=True)
    res2 = op.execute_delete(plan2, confirmed=True)
    assert res2.deleted_models == ["acme/ghost"]
    assert not os.path.lexists(link)
    assert any("already gone" in w for w in res2.warnings)


# --------------------------------------------------------------------------- #
# the confirmed gate (req. 3)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("bad", [False, None, 1, "yes"])
def test_execute_delete_requires_confirmed_true(classic_cache, bad):
    root = classic_cache.root
    before = hash_tree(root)
    scan = scan_cache(root)
    plan = op.plan_delete([model_of(scan, "acme/tiny-bert")])

    with pytest.raises(op.DeleteNotConfirmed):
        op.execute_delete(plan, confirmed=bad)
    assert hash_tree(root) == before                # nothing deleted


def test_execute_delete_default_confirmed_is_false(classic_cache):
    scan = scan_cache(classic_cache.root)
    plan = op.plan_delete([model_of(scan, "acme/tiny-bert")])
    with pytest.raises(op.DeleteNotConfirmed):
        op.execute_delete(plan)
    assert (classic_cache.root / "models--acme--tiny-bert").is_dir()


# --------------------------------------------------------------------------- #
# shared-blob acceptance: delete one of two, the other survives
# --------------------------------------------------------------------------- #
def test_delete_one_of_two_shared_models_keeps_shared_blob(shared_blob_cache):
    root = shared_blob_cache.root
    age_locks(root)                                 # idle fixture locks (ADL-19)
    scan = scan_cache(root)
    qwen = model_of(scan, QWEN)
    shared_id = qwen.shared_blobs[0]
    shared_blob = root / "blobs" / shared_id[:2] / shared_id
    sidecar = Path(str(shared_blob) + ".refs")
    shared_size = shared_blob.stat().st_size

    plan = op.plan_delete([qwen])
    exclusive_orphans = [p for p in plan.orphan_blobs]
    assert shared_blob not in exclusive_orphans and exclusive_orphans
    orphan_sizes = sum(p.stat().st_size for p in exclusive_orphans)
    res = op.execute_delete(plan, confirmed=True)

    assert res.errors == []
    assert res.deleted_models == [QWEN]
    # the shared blob is kept with its .refs rewritten to the survivor only
    assert shared_blob.exists()
    lines = [ln for ln in sidecar.read_text().splitlines() if ln.strip()]
    assert lines == [f"models--nokeepai--Qwen4-35B-A3B-Unbound-GGUF/blobs/{shared_id}"]
    assert shared_blob in res.kept_shared_blobs
    # exclusive hub blobs + sidecars + now-empty <xx> dirs are gone
    for p in exclusive_orphans:
        assert not p.exists()
        assert not Path(str(p) + ".refs").exists()
        assert not Path(str(p) + ".lock").exists()
    # freed_bytes == the sum of the removed blob sizes (the exclusive hub blobs)
    assert res.freed_bytes == orphan_sizes == qwen.size_exclusive
    assert res.removed_blobs == sorted(exclusive_orphans, key=str)
    assert shared_blob.stat().st_size == shared_size
    # the surviving model rescans COMPLETE
    scan2 = scan_cache(root)
    nokeep2 = model_of(scan2, NOKEEP)
    assert nokeep2.state is CacheState.COMPLETE
    assert QWEN not in [m.repo_id for m in scan2.models]
    # shared marker / CACHEDIR.TAG untouched
    assert (root / "blobs" / ".huggingface-shared-blobs").exists()
    assert (root / "CACHEDIR.TAG").exists()


def test_delete_both_shared_models_removes_orphan_blob(shared_blob_cache):
    root = shared_blob_cache.root
    scan = scan_cache(root)
    qwen = model_of(scan, QWEN)
    nokeep = model_of(scan, NOKEEP)
    shared_id = qwen.shared_blobs[0]
    shared_blob = root / "blobs" / shared_id[:2] / shared_id
    shared_size = shared_blob.stat().st_size
    sidecar = Path(str(shared_blob) + ".refs")
    total = qwen.size_logical + nokeep.size_logical - shared_size

    plan = op.plan_delete([qwen, nokeep])
    res = op.execute_delete(plan, confirmed=True)

    assert res.errors == []
    assert set(res.deleted_models) == {QWEN, NOKEEP}
    assert not shared_blob.exists()
    assert not sidecar.exists()
    assert not (root / "blobs" / shared_id[:2]).exists()   # empty <xx> dir removed
    assert res.removed_blobs == sorted(plan.orphan_blobs, key=str)
    assert res.freed_bytes == total
    assert res.kept_shared_blobs == []
    scan2 = scan_cache(root)
    assert [m.repo_id for m in scan2.models] == [BGE]
    assert (root / "blobs" / ".huggingface-shared-blobs").exists()


def test_delete_classic_model_frees_blob_sizes(classic_cache):
    root = classic_cache.root
    scan = scan_cache(root)
    bert = model_of(scan, "acme/tiny-bert")
    blob_sizes = sum(
        os.lstat(p).st_size for p in (bert.path / "blobs").iterdir()
        if p.is_file() and not p.is_symlink()
    )
    plan = op.plan_delete([bert])
    res = op.execute_delete(plan, confirmed=True)

    assert res.errors == []
    assert not (root / "models--acme--tiny-bert").exists()
    assert res.freed_bytes == blob_sizes == plan.bytes_freed
    # the sibling model is untouched
    assert (root / "models--acme--tiny-gpt").is_dir()
    assert [m.repo_id for m in scan_cache(root).models] == ["acme/tiny-gpt"]


# --------------------------------------------------------------------------- #
# orphan hub blob GC (refcount == 0) and .incomplete protection
# --------------------------------------------------------------------------- #
def test_orphan_hub_blob_refcount_zero_is_garbage_collected(shared_blob_cache):
    root = shared_blob_cache.root
    orphan, orphan_bytes = _hub_blob_unique(root, b"ORPHAN-HUB-BLOB-" * 10)
    assert build_blob_index(root)[orphan].refcount == 0
    scan = scan_cache(root)
    plan = op.plan_delete([model_of(scan, BGE)])

    assert orphan in plan.orphan_blobs
    res = op.execute_delete(plan, confirmed=True)

    assert not orphan.exists()
    assert orphan in res.removed_blobs
    assert not orphan.parent.exists()               # the now-empty <xx> dir goes too
    assert res.freed_bytes == plan.bytes_freed + orphan_bytes


def test_incomplete_hub_blob_is_never_garbage_collected(shared_blob_cache):
    root = shared_blob_cache.root
    sha = sha256_of(b"in-flight")
    inc = root / "blobs" / sha[:2] / f"{sha}.incomplete"
    inc.parent.mkdir(parents=True, exist_ok=True)
    inc.write_bytes(b"in-flight")
    scan = scan_cache(root)
    plan = op.plan_delete([model_of(scan, BGE)])
    assert inc not in plan.orphan_blobs

    res = op.execute_delete(plan, confirmed=True)
    assert inc.exists() and inc not in res.removed_blobs


def test_empty_refs_sidecar_kept_when_blob_survives(shared_blob_cache, tmp_path):
    """req. 4: an emptied .refs is deleted only if the blob itself is gone."""
    root = shared_blob_cache.root
    # an extra hub blob referenced ONLY by the model we are about to unlink_only
    # is simulated via a blob whose sole referrer line belongs to a deleted model
    # but which must survive because another unlink_only entry keeps it alive.
    scan = scan_cache(root)
    nokeep = model_of(scan, NOKEEP)
    qwen = model_of(scan, QWEN)
    # make nokeep's model dir an external symlink so it becomes unlink_only
    ext_dir = tmp_path / "ext" / "nokeep"
    ext_dir.parent.mkdir(parents=True)
    (root / "models--nokeepai--Qwen4-35B-A3B-Unbound-GGUF").rename(ext_dir)
    os.symlink(ext_dir, root / "models--nokeepai--Qwen4-35B-A3B-Unbound-GGUF")
    scan = scan_cache(root)
    nokeep = model_of(scan, NOKEEP)
    qwen = model_of(scan, QWEN)
    shared_id = qwen.shared_blobs[0]
    sidecar = root / "blobs" / shared_id[:2] / f"{shared_id}.refs"

    # delete qwen (delete_dir) + unlink_only nokeep: the shared blob's two lines
    # both go; the blob must be KEPT (unlink_only frees no data) → empty .refs kept
    plan = op.plan_delete([qwen, nokeep])
    assert plan.entries[0].action == "delete_dir"
    assert plan.entries[1].action == "unlink_only"
    shared_blob = root / "blobs" / shared_id[:2] / shared_id
    assert shared_blob in plan.kept_shared_blobs
    res = op.execute_delete(plan, confirmed=True)

    assert res.errors == []
    assert shared_blob.exists()                     # unlink_only freed no data
    assert sidecar.exists()                         # empty sidecar kept (blob survives)
    assert sidecar.read_text().strip() == ""


# --------------------------------------------------------------------------- #
# lock dirs, idempotency, .refs/.huggingface-shared-blobs/CACHEDIR.TAG rules
# --------------------------------------------------------------------------- #
def test_lock_dirs_removed_only_for_deleted_models(shared_blob_cache):
    root = shared_blob_cache.root
    (root / ".locks" / "studio-main.lock").write_text("")
    (root / ".locks" / "studio-main.json").write_text("{}")
    other = root / ".locks" / "models--someone--else"
    other.mkdir(parents=True)
    (other / "x.lock").write_text("")

    scan = scan_cache(root)
    plan = op.plan_delete([model_of(scan, QWEN)])
    res = op.execute_delete(plan, confirmed=True)

    assert res.errors == []
    assert not (root / ".locks" / "models--unsloth--Qwen4-35B-A3B-GGUF").exists()
    assert (root / ".locks" / "models--nokeepai--Qwen4-35B-A3B-Unbound-GGUF").is_dir()
    assert (root / ".locks" / "studio-main.lock").exists()
    assert (root / ".locks" / "studio-main.json").exists()
    assert other.is_dir()


def test_execute_delete_is_idempotent(classic_cache):
    root = classic_cache.root
    scan = scan_cache(root)
    plan = op.plan_delete([model_of(scan, "acme/tiny-bert")])
    res1 = op.execute_delete(plan, confirmed=True)
    assert res1.deleted_models == ["acme/tiny-bert"] and res1.errors == []

    res2 = op.execute_delete(plan, confirmed=True)   # same plan, second time
    assert res2.deleted_models == []
    assert res2.errors == []
    assert res2.freed_bytes == 0
    assert any("already gone" in w for w in res2.warnings)


def test_partial_failure_is_collected_not_raised(classic_cache, monkeypatch):
    root = classic_cache.root
    scan = scan_cache(root)
    bert = model_of(scan, "acme/tiny-bert")
    gpt = model_of(scan, "acme/tiny-gpt")
    plan = op.plan_delete([bert, gpt])

    real_rmtree = op._rmtree_no_follow

    def flaky(path):
        if path.name == "models--acme--tiny-bert":
            raise OSError("simulated EBUSY")
        return real_rmtree(path)

    monkeypatch.setattr(op, "_rmtree_no_follow", flaky)
    res = op.execute_delete(plan, confirmed=True)

    assert len(res.errors) == 1 and "simulated EBUSY" in res.errors[0]
    assert res.deleted_models == ["acme/tiny-gpt"]
    assert (root / "models--acme--tiny-bert").is_dir()      # failed one untouched
    assert not (root / "models--acme--tiny-gpt").exists()


def test_progress_is_reported_per_model(classic_cache):
    scan = scan_cache(classic_cache.root)
    plan = op.plan_delete([model_of(scan, "acme/tiny-bert"),
                           model_of(scan, "acme/tiny-gpt")])
    calls: list[tuple] = []
    res = op.execute_delete(plan, confirmed=True,
                            progress=lambda d, t, m: calls.append((d, t, m)))
    assert res.errors == []
    assert [c[2] for c in calls[:2]] == ["deleted acme/tiny-bert", "deleted acme/tiny-gpt"]
    assert calls[-1][2] == "delete complete" and calls[-1][0] == calls[-1][1]


def test_cancel_between_models(classic_cache):
    scan = scan_cache(classic_cache.root)
    plan = op.plan_delete([model_of(scan, "acme/tiny-bert"),
                           model_of(scan, "acme/tiny-gpt")])
    token = CancelToken()

    def progress(d, t, m):
        token.cancel()                               # cancel after the first model

    with pytest.raises(Exception) as ei:
        op.execute_delete(plan, confirmed=True, progress=progress, cancel=token)
    assert type(ei.value).__name__ == "Cancelled"
    assert not (classic_cache.root / "models--acme--tiny-bert").exists()
    assert (classic_cache.root / "models--acme--tiny-gpt").is_dir()


# --------------------------------------------------------------------------- #
# safety guards (req. 4)
# --------------------------------------------------------------------------- #
def test_read_only_mount_blocked_via_scan_flag(shared_blob_cache):
    root = shared_blob_cache.root
    table = MountTable(entries=[MountInfo(
        device="/dev/sda1", mountpoint=Path("/"), fstype="ext4",
        options=("ro",), read_only=True,
    )])
    scan = scan_cache(root, mounts=table)
    qwen = model_of(scan, QWEN)
    assert qwen.read_only is True
    plan = op.plan_delete([qwen])
    before = hash_tree(root)

    with pytest.raises(op.DeleteBlocked) as ei:
        op.execute_delete(plan, confirmed=True)
    assert ei.value.code == "read_only"
    assert hash_tree(root) == before


def test_read_only_mount_blocked_via_mounts_kwarg(classic_cache):
    scan = scan_cache(classic_cache.root)
    plan = op.plan_delete([model_of(scan, "acme/tiny-bert")])
    table = MountTable(entries=[MountInfo(
        device="/dev/sda1", mountpoint=Path("/"), fstype="ext4",
        options=("ro",), read_only=True,
    )])
    with pytest.raises(op.DeleteBlocked) as ei:
        op.execute_delete(plan, confirmed=True, mounts=table)
    assert ei.value.code == "read_only"
    assert (classic_cache.root / "models--acme--tiny-bert").is_dir()


def test_path_outside_cache_root_guard(tmp_path):
    cache = tmp_path / "hub"
    cache.mkdir()
    outside = tmp_path / "elsewhere" / "models--acme--x"
    outside.mkdir(parents=True)
    (outside / "keep.txt").write_text("precious")
    m = ModelEntry(repo_id="acme/x", path=outside)
    plan = op.DeletePlan(entries=[op.DeleteEntry(model=m, action="delete_dir",
                                                 target=outside)],
                         cache_root=cache)

    with pytest.raises(op.DeleteBlocked) as ei:
        op.execute_delete(plan, confirmed=True)
    assert ei.value.code == "outside_cache_root"
    assert (outside / "keep.txt").exists()


def test_target_mismatch_is_blocked(external_model_cache, tmp_path):
    root = external_model_cache.root
    scan = scan_cache(root)
    moved = model_of(scan, "acme/moved-model")
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    (decoy / "file.txt").write_text("keep me")

    plan = op.plan_delete([moved], include_target=True)
    plan.entries[0].target = decoy                   # hand-edited plan

    with pytest.raises(op.DeleteBlocked) as ei:
        op.execute_delete(plan, confirmed=True)
    assert ei.value.code == "unsafe_path"
    assert decoy.is_dir() and (decoy / "file.txt").exists()
    assert os.path.lexists(root / "models--acme--moved-model")


def test_lock_dir_outside_cache_is_blocked(classic_cache, tmp_path):
    scan = scan_cache(classic_cache.root)
    plan = op.plan_delete([model_of(scan, "acme/tiny-bert")])
    outside = tmp_path / "not-locks" / "models--acme--tiny-bert"
    outside.mkdir(parents=True)
    plan.locks_to_remove.append(outside)

    with pytest.raises(op.DeleteBlocked) as ei:
        op.execute_delete(plan, confirmed=True)
    assert ei.value.code == "outside_cache_root"
    assert outside.is_dir()


def test_missing_cache_root_is_blocked(classic_cache):
    scan = scan_cache(classic_cache.root)
    plan = op.plan_delete([model_of(scan, "acme/tiny-bert")])
    plan.cache_root = None
    with pytest.raises(op.DeleteBlocked) as ei:
        op.execute_delete(plan, confirmed=True)
    assert ei.value.code == "missing_cache_root"


def test_unlink_only_refuses_real_directory(classic_cache):
    """A stale plan saying unlink_only on a real dir must never rmtree it."""
    root = classic_cache.root
    scan = scan_cache(root)
    bert = model_of(scan, "acme/tiny-bert")
    plan = op.plan_delete([bert])
    plan.entries[0].action = "unlink_only"           # hand-edited / stale

    res = op.execute_delete(plan, confirmed=True)
    assert res.deleted_models == []
    assert len(res.errors) == 1 and "unlink_only" in res.errors[0]
    assert (root / "models--acme--tiny-bert").is_dir()


def test_delete_dir_unlinks_when_path_is_symlink(classic_cache, tmp_path):
    """req. 4: delete_dir on a symlinked path unlinks, never follows."""
    root = classic_cache.root
    scan = scan_cache(root)
    bert = model_of(scan, "acme/tiny-bert")
    target = tmp_path / "external-target"
    (root / "models--acme--tiny-bert").rename(target)
    os.symlink(target, root / "models--acme--tiny-bert")
    plan = op.plan_delete([bert])
    plan.entries[0].action = "delete_dir"            # force the delete_dir branch

    res = op.execute_delete(plan, confirmed=True)
    assert res.errors == []
    assert not os.path.lexists(root / "models--acme--tiny-bert")
    assert target.is_dir() and (target / "blobs").is_dir()   # never followed


def test_delete_blocked_accepts_code_only_form():
    e = op.DeleteBlocked("read_only")
    assert e.code == "read_only" and e.reason and "read_only" in str(e)
    e2 = op.DeleteBlocked("custom reason", "unsafe_path")
    assert e2.code == "unsafe_path" and "custom reason" in str(e2)


# --------------------------------------------------------------------------- #
# live cache — read-only plan only (never executed)
# --------------------------------------------------------------------------- #
@pytest.mark.realcache
def test_plan_delete_on_live_cache_is_sane_and_read_only(real_cache):
    scan = scan_cache(real_cache)
    assert scan.models, "live cache has models"
    target = max(scan.models, key=lambda m: m.size_exclusive)
    plan = op.plan_delete([target], cache_root=real_cache)

    assert len(plan.entries) == 1
    e = plan.entries[0]
    assert e.action == "delete_dir"
    assert e.bytes_freed == target.size_exclusive > 0
    assert plan.bytes_freed == target.size_exclusive
    assert e.target == target.path
    # nothing was touched
    assert Path(target.path).is_dir()
    assert all(p.exists() for p in plan.kept_shared_blobs)


# --------------------------------------------------------------------------- #
# .refs rewrite helper rules (req. 4)
# --------------------------------------------------------------------------- #
def test_rewrite_refs_sidecar_atomic_and_selective(tmp_path):
    sidecar = tmp_path / "abc.refs"
    sidecar.write_text(
        "models--a--one/blobs/abc\n"
        "models--b--two/blobs/abc\n"
        "models--c--three/blobs/abc\n"
    )
    blob = tmp_path / "abc"
    blob.write_bytes(b"x")
    warnings: list[str] = []

    changed = op._rewrite_refs_sidecar(sidecar, {"models--b--two"}, warnings)

    assert changed is True and warnings == []
    assert sidecar.read_text().splitlines() == [
        "models--a--one/blobs/abc",
        "models--c--three/blobs/abc",
    ]
    assert not [p for p in tmp_path.iterdir() if ".tmp" in p.name]   # atomic replace
    # a second pass with nothing to drop leaves the file alone
    assert op._rewrite_refs_sidecar(sidecar, {"models--zzz"}, warnings) is False


def test_rewrite_refs_sidecar_empty_kept_when_blob_exists(tmp_path):
    sidecar = tmp_path / "abc.refs"
    sidecar.write_text("models--a--one/blobs/abc\n")
    blob = tmp_path / "abc"
    blob.write_bytes(b"x")
    warnings: list[str] = []

    assert op._rewrite_refs_sidecar(sidecar, {"models--a--one"}, warnings) is True
    assert sidecar.exists() and sidecar.read_text() == ""    # blob survives → kept empty
    assert blob.exists()


def test_rewrite_refs_sidecar_empty_deleted_when_blob_gone(tmp_path):
    sidecar = tmp_path / "abc.refs"
    sidecar.write_text("models--a--one/blobs/abc\n")
    warnings: list[str] = []

    assert op._rewrite_refs_sidecar(sidecar, {"models--a--one"}, warnings) is True
    assert not sidecar.exists()                               # empty AND blob gone → deleted


def test_plan_warnings_flag_read_only_and_already_gone(classic_cache):
    scan = scan_cache(classic_cache.root)
    bert = model_of(scan, "acme/tiny-bert")
    bert.read_only = True
    plan = op.plan_delete([bert])
    assert any("read-only" in w for w in plan.warnings)

    # a hand-made entry whose directory does not exist → warning, no crash
    ghost = ModelEntry(repo_id="acme/ghost", path=classic_cache.root / "models--acme--ghost")
    plan2 = op.plan_delete([ghost])
    assert any("already gone" in w for w in plan2.warnings)
    res = op.execute_delete(plan2, confirmed=True)
    assert res.deleted_models == [] and res.errors == []
    assert any("already gone" in w for w in res.warnings)
