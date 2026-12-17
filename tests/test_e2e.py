"""SP-10 acceptance tests — end-to-end validation & master-plan §8 edge-case matrix.

Marker ``slow``: the module runs the full lifecycle on synthetic caches plus a
subprocess GUI smoke test.  Every mutation happens under ``tmp_path`` (or a
unique ``/dev/shm`` scratch dir for the cross-device case) — the live cache is
never touched (ADL-6).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat as _stat_mod
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

import hf_analyst.operations as op
from hf_analyst.config import Config
from hf_analyst.models import (
    CacheState,
    LinkStatus,
    MountInfo,
    MoveStyle,
    StorageTier,
)
from hf_analyst.scanner import MountTable, scan_cache, trace_chain
from hf_analyst.ui.delegates import RED, state_color
from hf_analyst.ui.main_window import MainWindow
from tests.conftest import build_model, link_hops, sha256_of

pytestmark = pytest.mark.slow

QWEN = "unsloth/Qwen4-35B-A3B-GGUF"
NOKEEP = "nokeepai/Qwen4-35B-A3B-Unbound-GGUF"
BGE = "unsloth/bge-small-en-v1.5"
SHARED_KEY = "Q8_0/Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf"

REPO_ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def model_of(scan, repo_id: str):
    for m in scan.models:
        if m.repo_id == repo_id:
            return m
    raise KeyError(repo_id)


def age_locks(cache_root: Path, hours: float = 48.0) -> None:
    """Make every ``*.lock`` under ``cache_root/.locks`` old (ADL-19)."""
    locks_dir = cache_root / ".locks"
    if not locks_dir.is_dir():
        return
    cutoff = time.time() - hours * 3600.0
    for p in sorted(locks_dir.rglob("*.lock"), key=str):
        try:
            os.utime(p, (cutoff, cutoff))
        except OSError:  # pragma: no cover - vanished lock
            pass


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
            out[rel] = ("file", st.st_size, hashlib.sha256(p.read_bytes()).hexdigest())
    return out


def snapshot_entries(dest_model_dir: Path) -> list[Path]:
    """All non-directory entries under ``snapshots/`` (lstat-based)."""
    out = []
    for p in sorted((dest_model_dir / "snapshots").rglob("*"), key=str):
        try:
            if not _stat_mod.S_ISDIR(os.lstat(p).st_mode):
                out.append(p)
        except OSError:  # pragma: no cover
            continue
    return out


def _pump(app, predicate, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.002)
    return bool(predicate())


# --------------------------------------------------------------------------- #
# SP-10 req. 10 — full lifecycle on the shared-blob fixture
# --------------------------------------------------------------------------- #
def test_full_lifecycle_shared_blob_cache(shared_blob_cache, tmp_path):
    root = shared_blob_cache.root
    age_locks(root)  # fixture locks are fresh; idle+old is the healthy state (ADL-19)

    hot = tmp_path / "hot"
    cold = tmp_path / "cold"
    hot.mkdir()
    cold.mkdir()
    cfg = Config()
    cfg.hot_storage_path = str(hot)
    cfg.cold_storage_path = str(cold)

    # -- 1. initial scan: states + sizes -------------------------------------- #
    scan = scan_cache(root, cfg)
    states = {m.repo_id: m.state for m in scan.models}
    assert states == {QWEN: CacheState.COMPLETE,
                      NOKEEP: CacheState.COMPLETE,
                      BGE: CacheState.COMPLETE}
    assert scan.total_logical_bytes == sum(m.size_logical for m in scan.models)
    shared_hub = [b for b in scan.hub_blobs if b.shared]
    assert len(shared_hub) == 1 and shared_hub[0].refcount == 2
    assert scan.total_unique_bytes == scan.total_logical_bytes - shared_hub[0].size
    qwen = model_of(scan, QWEN)
    assert qwen.size_shared == shared_hub[0].size
    assert qwen.quantizations == ["Q8_0"]
    # the shared-blob layout makes every Qwen snapshot entry a 2-hop cascade
    assert all(c.hop_count == 2 for c in qwen.chains.values())

    # -- 2. Move & Symlink to COLD -------------------------------------------- #
    plan = op.preflight_move(qwen, cold, MoveStyle.SYMLINK, scan, cfg)
    result = op.execute_move(plan)
    dest_cold = Path(plan.dest_model_dir)
    assert result.dest_model_dir == dest_cold
    link = root / "models--unsloth--Qwen4-35B-A3B-GGUF"
    assert link.is_symlink() and os.readlink(link) == str(dest_cold)
    for e in snapshot_entries(dest_cold):
        assert link_hops(e) == 1, f"{e} must be a clean 1-hop link"
        assert e.resolve().parent == dest_cold / "blobs"
    for b in (dest_cold / "blobs").iterdir():
        assert b.is_file() and not b.is_symlink()

    scan2 = scan_cache(root, cfg)
    moved = model_of(scan2, QWEN)
    assert moved.state is CacheState.COMPLETE, moved.problems
    assert moved.storage_tier is StorageTier.COLD
    assert moved.external_symlink is True
    assert moved.path is not None and moved.path.is_symlink()
    assert all(c.hop_count == 1 for c in moved.chains.values())

    # -- 3. move it back to HOT (re-point, no data copied) --------------------- #
    plan2 = op.preflight_move(moved, hot, MoveStyle.SYMLINK, scan2, cfg)
    assert plan2.is_repoint is True
    op.execute_move(plan2)
    dest_hot = Path(plan2.dest_model_dir)
    assert dest_hot == hot / "unsloth" / "Qwen4-35B-A3B-GGUF"
    assert os.readlink(link) == str(dest_hot)
    assert not dest_cold.exists()

    scan3 = scan_cache(root, cfg)
    back = model_of(scan3, QWEN)
    assert back.state is CacheState.COMPLETE, back.problems
    assert back.storage_tier is StorageTier.HOT
    assert back.external_symlink is True
    assert all(c.hop_count == 1 for c in back.chains.values())

    # -- 4. delete another model: the shared blob is kept ---------------------- #
    nokeep = model_of(scan3, NOKEEP)
    del_plan = op.plan_delete([nokeep], cache_root=root)
    assert shared_hub[0].path in del_plan.kept_shared_blobs
    del_result = op.execute_delete(del_plan, confirmed=True)
    assert del_result.errors == []
    assert not (root / "models--nokeepai--Qwen4-35B-A3B-Unbound-GGUF").exists()
    shared_blob = shared_hub[0].path
    assert shared_blob.is_file(), "shared blob must survive deleting one of its models"
    refs = Path(str(shared_blob) + ".refs").read_text().splitlines()
    assert len(refs) == 1 and "models--unsloth--Qwen4-35B-A3B-GGUF" in refs[0]

    scan4 = scan_cache(root, cfg)
    survivor = model_of(scan4, QWEN)
    assert survivor.state is CacheState.COMPLETE, survivor.problems
    assert {m.repo_id for m in scan4.models} == {QWEN, BGE}

    # -- 5. aborted download → PARTIAL → marker removed → COMPLETE ------------- #
    bge = shared_blob_cache.model(BGE)
    inc_sha = sha256_of(b"aborted-download-payload")
    inc_file = bge.path / "blobs" / f"{inc_sha}.incomplete"
    inc_file.write_bytes(b"partial-bytes")
    lock_dir = root / ".locks" / bge.dirname
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_file = lock_dir / f"{inc_sha}.lock"
    lock_file.write_text("")

    scan5 = scan_cache(root, cfg)
    assert model_of(scan5, BGE).state is CacheState.PARTIAL

    inc_file.unlink()
    lock_file.unlink()
    scan6 = scan_cache(root, cfg)
    assert model_of(scan6, BGE).state is CacheState.COMPLETE


def test_self_test_offscreen_against_synthetic_cache(shared_blob_cache, tmp_path):
    """``--self-test`` builds the window offscreen, scans, and exits 0."""
    age_locks(shared_blob_cache.root)  # fresh fixture locks read as active (ADL-19)
    env = dict(
        os.environ,
        QT_QPA_PLATFORM="offscreen",
        XDG_CONFIG_HOME=str(tmp_path / "xdg"),
        HF_HUB_CACHE=str(shared_blob_cache.root),
    )
    env.pop("HF_HOME", None)
    proc = subprocess.run(
        [sys.executable, "-m", "hf_analyst", "--self-test"],
        capture_output=True, text=True, env=env, timeout=60,
        cwd=str(REPO_ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    assert "models=3" in proc.stdout, proc.stdout
    assert "complete=3" in proc.stdout


# --------------------------------------------------------------------------- #
# SP-10 req. 11 — edge-case matrix (master plan §8)
# --------------------------------------------------------------------------- #
def test_matrix_broken_symlink_is_aborted_and_red(broken_cache):
    """Broken symlink in snapshots/ → ABORTED, red badge, no crash."""
    scan = scan_cache(broken_cache.root)
    m = model_of(scan, "acme/broken-links")
    assert m.state is CacheState.ABORTED
    assert m.problems, "the dangling link must be reported"
    assert any("missing.safetensors" in p or "broken" in p.lower() for p in m.problems)
    assert state_color(m.state) == RED


def test_matrix_circular_symlink_loop_is_fast(loop_cache):
    """Circular symlink → status LOOP and tracing returns in < 1 ms."""
    m = loop_cache.model("acme/looping")
    target = m.snapshot_dir / "a"
    trace_chain(target)  # warm-up
    t0 = time.perf_counter_ns()
    chain = trace_chain(target)
    elapsed_ms = (time.perf_counter_ns() - t0) / 1e6
    assert chain.status is LinkStatus.LOOP
    assert elapsed_ms < 1.0, f"loop tracing took {elapsed_ms:.3f} ms (target < 1 ms)"

    # the full scan terminates too and flags the model as aborted
    scan = scan_cache(loop_cache.root)
    mm = model_of(scan, "acme/looping")
    assert mm.state is CacheState.ABORTED
    assert any(c.status is LinkStatus.LOOP for c in mm.chains.values())


def test_matrix_cross_filesystem_move(shared_blob_cache, tmp_path):
    """Cross-device Move & Symlink — dest on /dev/shm when it is another device."""
    shm = Path("/dev/shm")
    if not (shm.is_dir() and os.access(shm, os.W_OK)
            and os.stat(shm).st_dev != os.stat(tmp_path).st_dev):
        pytest.skip("note: /dev/shm is not a separate writable device here — "
                    "cross-device move not exercised on this host")

    scratch = shm / f"hf-analyst-e2e-{uuid.uuid4().hex}"
    dest_root = scratch / "cold"
    try:
        dest_root.mkdir(parents=True)
        root = shared_blob_cache.root
        assert os.stat(dest_root).st_dev != os.stat(root).st_dev
        cfg = Config()
        cfg.cold_storage_path = str(dest_root)

        age_locks(root)
        scan = scan_cache(root, cfg)
        qwen = model_of(scan, QWEN)
        src_bytes = (qwen.path / "blobs").is_dir()

        plan = op.preflight_move(qwen, dest_root, MoveStyle.SYMLINK, scan, cfg)
        result = op.execute_move(plan)
        dest = Path(plan.dest_model_dir)
        assert result.dest_model_dir == dest and dest.is_dir()
        assert os.stat(dest).st_dev != os.stat(root).st_dev

        link = root / "models--unsloth--Qwen4-35B-A3B-GGUF"
        assert link.is_symlink() and os.readlink(link) == str(dest)
        for e in snapshot_entries(dest):
            assert link_hops(e) == 1 and e.is_file()
        # content crossed the device boundary intact
        shared_bytes = b"SHARED-WEIGHT-BLOCK-" * 64
        copied = list((dest / "blobs").iterdir())
        assert any(p.read_bytes() == shared_bytes for p in copied)
        assert src_bytes

        scan2 = scan_cache(root, cfg)
        moved = model_of(scan2, QWEN)
        assert moved.state is CacheState.COMPLETE, moved.problems
        assert moved.storage_tier is StorageTier.COLD
        assert moved.external_symlink is True
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def test_matrix_insufficient_space_aborts_before_copying(classic_cache, tmp_path,
                                                          monkeypatch):
    """No free space on destination → clean MoveBlocked, nothing created."""
    dest_root = tmp_path / "dest"
    dest_root.mkdir()
    monkeypatch.setattr(op.shutil, "disk_usage",
                        lambda p: SimpleNamespace(total=1, used=0, free=0))
    scan = scan_cache(classic_cache.root)
    model = model_of(scan, "acme/tiny-bert")
    before = hash_tree(classic_cache.root)

    with pytest.raises(op.MoveBlocked) as ei:
        op.preflight_move(model, dest_root, MoveStyle.PRUNE, scan)
    assert ei.value.code == "insufficient_space"
    assert not (dest_root / "acme").exists()
    assert hash_tree(classic_cache.root) == before


def test_matrix_delete_symlinked_model_both_choices(tmp_path):
    """Deleting a symlinked model: unlink-only vs unlink+target."""
    root = tmp_path / "hub"
    root.mkdir()
    built = build_model(tmp_path / "cold", "acme", "moved-model",
                        {"config.json": b'{"torch_dtype": "float16"}',
                         "model.safetensors": b"cold-weights" * 8})
    link = root / "models--acme--moved-model"
    os.symlink(built.path, link)

    # choice 1 (dialog default): unlink only → the target data stays
    scan = scan_cache(root)
    m = model_of(scan, "acme/moved-model")
    assert m.external_symlink is True
    plan = op.plan_delete([m], cache_root=root)
    assert plan.entries[0].action == "unlink_only"
    op.execute_delete(plan, confirmed=True)
    assert not os.path.lexists(link)
    assert built.path.is_dir() and (built.path / "blobs").is_dir()

    # choice 2: unlink + delete the target data too
    os.symlink(built.path, link)
    scan2 = scan_cache(root)
    m2 = model_of(scan2, "acme/moved-model")
    plan2 = op.plan_delete([m2], delete_targets={"acme/moved-model"}, cache_root=root)
    assert plan2.entries[0].action == "unlink_and_target"
    op.execute_delete(plan2, confirmed=True)
    assert not os.path.lexists(link)
    assert not built.path.exists()


def test_matrix_readonly_cache_root_disables_destructive_actions(qapp, classic_cache,
                                                                  tmp_path):
    """Read-only cache root → move/delete/redownload disabled + status message."""
    table = MountTable(entries=[MountInfo(
        device="/dev/sda1", mountpoint=Path("/"), fstype="ext4",
        options=("ro",), read_only=True,
    )])
    scan = scan_cache(classic_cache.root, mounts=table)
    assert scan.read_only is True

    cfg = Config()
    w = MainWindow(cfg, config_path=tmp_path / "config.json")
    try:
        w.apply_scan(scan)
        w.source_model.check_all()
        assert w.checked_models(), "models must be checkable even when read-only"
        assert not w.act_move_hot.isEnabled()
        assert not w.act_move_cold.isEnabled()
        assert not w.act_move_elsewhere.isEnabled()
        assert not w.act_delete.isEnabled()
        assert not w.act_redownload.isEnabled()
        assert w.act_rescan.isEnabled()
        assert "read-only" in w.statusBar().currentMessage().lower()
    finally:
        w.close()


# --------------------------------------------------------------------------- #
# SP-08 handoff — startup journal recovery hook (SP-10 wiring)
# --------------------------------------------------------------------------- #
def test_startup_recovers_interrupted_move(qapp, tmp_path):
    """A crashed move's leftovers are cleaned when the window is built."""
    cache = tmp_path / "hub"
    cache.mkdir()
    dest_root = tmp_path / "cold"
    target = dest_root / "acme" / "x"
    target.mkdir(parents=True)
    (target / "blobs").mkdir()
    (target / "blobs" / "deadbeef").write_bytes(b"data")
    link = cache / "models--acme--x"
    os.symlink(str(target), link)
    old = cache / "models--acme--x.hfmove-old-12345"
    old.mkdir()
    (old / "leftover").write_text("stale copy")

    cfg = Config()
    cfg.cache_root_override = str(cache)
    cfg.cold_storage_path = str(dest_root)
    w = MainWindow(cfg, config_path=tmp_path / "config.json")
    try:
        actions = w.recovered_move_actions
        assert any(a["action"] == "removed_old_dir" for a in actions)
        assert not old.exists()
        assert link.is_symlink() and link.resolve() == target
        assert "Recovered" in w.statusBar().currentMessage()
    finally:
        w.close()


def test_startup_recovery_is_skipped_without_destination_roots(qapp, tmp_path):
    """No Hot/Cold/custom destination configured → the sweep does not run."""
    cache = tmp_path / "hub"
    cache.mkdir()
    old = cache / "models--acme--x.hfmove-old-999"
    old.mkdir()
    cfg = Config()
    cfg.cache_root_override = str(cache)
    w = MainWindow(cfg, config_path=tmp_path / "config.json")
    try:
        assert w.recovered_move_actions == []
        assert old.exists(), "no destination configured → nothing is swept"
    finally:
        w.close()


# --------------------------------------------------------------------------- #
# report script — docs/real-cache-scan.md generator (synthetic cache)
# --------------------------------------------------------------------------- #
def test_report_script_renders_synthetic_cache(shared_blob_cache, tmp_path):
    out = tmp_path / "report.md"
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "report_real_cache.py"),
         "--cache", str(shared_blob_cache.root), "--out", str(out)],
        capture_output=True, text=True, timeout=120, cwd=str(REPO_ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    text = out.read_text()
    assert "| Models | 3 |" in text
    assert f"`{QWEN}`" in text
    assert "Cascaded snapshot entries" in text
    assert "Shared blobs (refcount > 1)" in text
    assert "total_unique_bytes" in text
    assert "read-only" in text.lower()


# --------------------------------------------------------------------------- #
# installer / launcher template (SP-10 reqs. 1-7) — syntax + dry-run only
# --------------------------------------------------------------------------- #
def test_install_script_syntax_and_dry_run(tmp_path):
    """`bash -n` both scripts; `--dry-run` prints the steps and writes nothing."""
    for name in ("install.sh", "uninstall.sh"):
        proc = subprocess.run(["bash", "-n", str(REPO_ROOT / name)],
                              capture_output=True, text=True)
        assert proc.returncode == 0, f"{name}: {proc.stderr}"

    env = dict(
        os.environ,
        XDG_DATA_HOME=str(tmp_path / "xdg-data"),
        XDG_CONFIG_HOME=str(tmp_path / "xdg-config"),
    )

    proc = subprocess.run(["bash", str(REPO_ROOT / "install.sh"), "--dry-run"],
                          capture_output=True, text=True, env=env,
                          cwd=str(REPO_ROOT))
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    assert "pip install -r" in out and "pip install -e" in out
    assert "hf-cache-analyst.desktop" in out
    assert not (tmp_path / "xdg-data").exists(), "--dry-run must write nothing"

    proc2 = subprocess.run(
        ["bash", str(REPO_ROOT / "install.sh"), "--dry-run", "--uninstall"],
        capture_output=True, text=True, env=env, cwd=str(REPO_ROOT))
    assert proc2.returncode == 0, proc2.stderr
    assert "hf-cache-analyst.desktop" in proc2.stdout
    assert "hf-cache-analyst" in proc2.stdout  # settings dir mentioned as kept
    assert (REPO_ROOT / ".venv").exists()      # dry-run removed nothing

    # the desktop-entry template carries the contract fields
    text = (REPO_ROOT / "hf-cache-analyst.desktop").read_text()
    for needle in ("Type=Application", "Name=HF Cache Analyst", "Exec=@EXEC@",
                   "Icon=drive-harddisk", "Terminal=false",
                   "Categories=Utility;FileTools;"):
        assert needle in text
