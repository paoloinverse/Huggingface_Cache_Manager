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


# --------------------------------------------------------------------------- #
# SP-15 — multi-root end-to-end lifecycle (discover → scan → tree → ops)
# --------------------------------------------------------------------------- #
from hf_analyst.models import CacheScan, Cancelled, LayoutKind, RootKind  # noqa: E402
from hf_analyst.multiscan import scan_roots  # noqa: E402
from hf_analyst.roots import discover_roots  # noqa: E402


def _discover_and_scan(mr, cfg=None, mounts=None):
    from hf_analyst.multiscan import scan_roots
    from hf_analyst.roots import discover_roots

    cfg = cfg if cfg is not None else mr.config
    mounts = mounts if mounts is not None else MountTable()
    roots = discover_roots(cfg, env=mr.env, home=mr.home, mounts=mounts)
    scan = scan_roots(roots, config=cfg, mounts=mounts)
    return roots, scan


def _walk_proxy(proxy, model, parent=None):
    from PySide6.QtCore import QModelIndex

    parent = parent if parent is not None else QModelIndex()
    out = []
    for r in range(proxy.rowCount(parent)):
        idx = proxy.index(r, 0, parent)
        node = model.node_for(proxy.mapToSource(idx))
        if node is not None:
            out.append(node)
        out.extend(_walk_proxy(proxy, model, idx))
    return out


def _visible_models(proxy, model) -> set[str]:
    from hf_analyst.ui.tree_model import ModelNode

    return {n.model.repo_id for n in _walk_proxy(proxy, model)
            if isinstance(n, ModelNode)}


def stat_tree(root: Path) -> dict:
    """Cheap metadata fingerprint of a tree (no file content is read)."""
    out: dict[str, tuple] = {}
    for p in sorted(root.rglob("*"), key=str):
        st = os.lstat(p)
        rel = str(p.relative_to(root))
        if _stat_mod.S_ISLNK(st.st_mode):
            out[rel] = ("link", os.readlink(p))
        elif _stat_mod.S_ISDIR(st.st_mode):
            out[rel] = ("dir",)
        else:
            out[rel] = ("file", st.st_size, st.st_mtime_ns)
    return out


def test_multi_root_discovery_scan_and_json_round_trip(multi_root_home):
    """Req. 8 — discovery order/kinds/sources, merged scan, JSON round-trip."""
    from hf_analyst.models import LayoutKind, RootKind
    from hf_analyst.multiscan import scan_roots
    from hf_analyst.roots import discover_roots

    mr = multi_root_home
    mounts = MountTable()
    roots = discover_roots(mr.config, env=mr.env, home=mr.home, mounts=mounts)

    assert [r.kind for r in roots] == [
        RootKind.HF_CACHE, RootKind.UNSLOTH, RootKind.LMSTUDIO,
        RootKind.HF_CACHE_EXTERNAL, RootKind.MODELS_FOLDER,
        RootKind.MODELS_FOLDER, RootKind.MODELS_FOLDER,
    ]
    assert [r.source for r in roots] == [
        "default", "default", "default", "user", "user", "user", "user",
    ]
    assert [Path(r.path) for r in roots] == [
        mr.hf_root, mr.unsloth_root, mr.lmstudio_root, mr.external_hf_root,
        mr.generic_root, mr.missing_root, mr.nested_root,
    ]
    # duplicate user root (same path as the external HF cache) was dropped and
    # the kept root records it
    ext = next(r for r in roots if r.kind is RootKind.HF_CACHE_EXTERNAL)
    assert any("also detected as models_folder (user)" in w for w in ext.warnings)
    assert sum(1 for r in roots if Path(r.path) == mr.external_hf_root) == 1
    # nested root kept + flagged on both sides
    nested = next(r for r in roots if Path(r.path) == mr.nested_root)
    generic = next(r for r in roots if Path(r.path) == mr.generic_root)
    assert any("nested inside" in w for w in nested.warnings)
    assert any("has a root nested inside it" in w for w in generic.warnings)
    # missing user root kept with a problem
    missing = next(r for r in roots if Path(r.path) == mr.missing_root)
    assert missing.exists is False
    assert any("does not exist" in p for p in missing.problems)

    scan = scan_roots(roots, config=mr.config, mounts=mounts)
    # per-root totals: HF 3 (2 shared + 1 partial), Unsloth 2, LM Studio 2,
    # external HF 1, generic 2, missing 0, nested 0 (duplicate model deduped)
    assert [r.model_count for r in scan.roots] == [3, 2, 2, 1, 2, 0, 0]
    assert len(scan.models) == 10
    assert scan.total_logical_bytes == sum(m.size_logical for m in scan.models)
    assert scan.total_unique_bytes == sum(r.total_unique_bytes for r in scan.roots)
    by_repo = {m.repo_id: m for m in scan.models}
    assert by_repo["acme/partial-model"].state is CacheState.PARTIAL
    assert by_repo["lmstudio-community/Half-GGUF"].state is CacheState.PARTIAL
    assert by_repo["acme/shared-alpha"].size_shared > 0
    # the nested root's model was dropped as a duplicate of the generic root's
    assert any("duplicate model pub-model" in w for w in nested.warnings)
    # every model is tagged with its root identity and layout
    for m in scan.models:
        assert m.root_id and m.root_kind is not None
        assert m.layout in (LayoutKind.HF_HUB, LayoutKind.FLAT, LayoutKind.PUBLISHER_MODEL)
    hf_models = [m for m in scan.models if m.root_kind is RootKind.HF_CACHE]
    assert all(m.layout is LayoutKind.HF_HUB for m in hf_models)
    hf_root_ids = {r.id for r in scan.roots if r.is_hf_layout}
    assert hf_root_ids and all(b.root_id in hf_root_ids for b in scan.hub_blobs)
    assert any(b.root_id == scan.roots[0].id for b in scan.hub_blobs)

    # JSON round-trip keeps roots, tags and totals
    text = scan.to_json()
    data = json.loads(text)
    assert len(data["roots"]) == 7
    assert all("root_id" in m and "root_kind" in m and "layout" in m
               for m in data["models"])
    assert all("root_id" in b for b in data["hub_blobs"])
    back = CacheScan.from_json(text)
    assert [r.id for r in back.roots] == [r.id for r in scan.roots]
    assert [r.kind for r in back.roots] == [r.kind for r in scan.roots]
    assert [(m.repo_id, m.root_id, m.root_kind, m.layout, m.state)
            for m in back.models] == [
        (m.repo_id, m.root_id, m.root_kind, m.layout, m.state)
        for m in scan.models
    ]
    assert back.total_unique_bytes == scan.total_unique_bytes
    assert back.total_logical_bytes == scan.total_logical_bytes
    assert [b.root_id for b in back.hub_blobs] == [b.root_id for b in scan.hub_blobs]


def test_multi_root_tree_model_check_filter_search(qapp, multi_root_home):
    """Req. 8 — one root row per tree, root check → all models, proxy filter/search."""
    from PySide6.QtCore import Qt

    from hf_analyst.models import RootKind
    from hf_analyst.ui.tree_model import CacheFilterProxy, CacheTreeModel, RootNode

    _roots, scan = _discover_and_scan(multi_root_home)
    model = CacheTreeModel()
    model.set_scan(scan)

    assert len(model.root_nodes) == len(scan.roots) == 7
    assert [n.root.id for n in model.root_nodes] == [r.id for r in scan.roots]

    # check the LM Studio root row → all its models get checked, others untouched
    lm = next(r for r in scan.roots if r.kind is RootKind.LMSTUDIO)
    lm_idx = model.index_for_root(lm.id)
    assert lm_idx.isValid()
    assert model.setData(lm_idx, Qt.CheckState.Checked, Qt.ItemDataRole.CheckStateRole)
    checked = model.checked_models_by_root()
    assert set(checked) == {lm.id}
    assert {m.repo_id for m in checked[lm.id]} == {
        "lmstudio-community/Qwen3-8B-GGUF", "lmstudio-community/Half-GGUF",
    }
    # check the HF root row too → both roots grouped by root id
    hf = next(r for r in scan.roots if r.kind is RootKind.HF_CACHE)
    assert model.setData(model.index_for_root(hf.id), Qt.CheckState.Checked,
                         Qt.ItemDataRole.CheckStateRole)
    assert set(model.checked_models_by_root()) == {lm.id, hf.id}
    assert len(model.checked_models_by_root()[hf.id]) == 3
    model.clear_checks()

    # proxy: root filter shows only that tree's models
    proxy = CacheFilterProxy()
    proxy.setSourceModel(model)
    proxy.set_root_filter(lm.id)
    rows = _walk_proxy(proxy, model)
    visible_roots = [n for n in rows if isinstance(n, RootNode)]
    assert [r.root.id for r in visible_roots] == [lm.id]
    assert _visible_models(proxy, model) == {
        "lmstudio-community/Qwen3-8B-GGUF", "lmstudio-community/Half-GGUF",
    }
    proxy.set_root_filter(None)
    assert len([n for n in _walk_proxy(proxy, model) if isinstance(n, RootNode)]) == 7

    # search: root-level "lmstudio" matches only the LM Studio tree
    proxy.set_search_text("lmstudio")
    assert [n.root.id for n in _walk_proxy(proxy, model) if isinstance(n, RootNode)] == [lm.id]
    assert _visible_models(proxy, model) == {
        "lmstudio-community/Qwen3-8B-GGUF", "lmstudio-community/Half-GGUF",
    }
    # model-level quant search across trees
    proxy.set_search_text("Q8_0")
    assert _visible_models(proxy, model) == {"flat-model", "acme/pub-model"}
    proxy.set_search_text("")
    proxy.set_root_filter(None)


def test_multi_root_lifecycle_operations(multi_root_home, tmp_path):
    """Req. 8 — delete / move / prune / rescan across roots, per SP-09/14 rules."""
    from hf_analyst.models import RootKind
    from hf_analyst.operations import (
        execute_delete,
        execute_move,
        plan_delete,
        preflight_move,
    )

    mr = multi_root_home
    hot = tmp_path / "hot"
    cold = tmp_path / "cold"
    hot.mkdir()
    cold.mkdir()
    cfg = mr.config
    cfg.hot_storage_path = str(hot)
    cfg.cold_storage_path = str(cold)

    _roots, scan = _discover_and_scan(mr, cfg=cfg)

    def by_repo(sc, repo):
        return next(m for m in sc.models if m.repo_id == repo)

    # -- 1. delete the LM Studio partial model: measured bytes, others intact -- #
    untouched = [mr.hf_root, mr.unsloth_root, mr.external_hf_root, mr.generic_root]
    before = {str(p): hash_tree(p) for p in untouched}
    lm_partial = by_repo(scan, "lmstudio-community/Half-GGUF")
    lm_partial_dir = Path(lm_partial.path)
    expected_freed = sum(
        p.stat().st_size for p in lm_partial_dir.rglob("*")
        if p.is_file() and not p.is_symlink()
    )
    plan = plan_delete([lm_partial], cache_root=mr.lmstudio_root)
    result = execute_delete(plan, confirmed=True)
    assert result.errors == []
    assert result.freed_bytes == expected_freed
    assert not lm_partial_dir.exists()
    for p in untouched:
        assert hash_tree(p) == before[str(p)], f"{p} must stay byte-identical"
    # the complete LM Studio sibling survives for the prune-move below
    assert (mr.lmstudio_root / "lmstudio-community" / "Qwen3-8B-GGUF").is_dir()

    # -- 2. delete an HF model: shared blob kept, survivor COMPLETE ----------- #
    beta = by_repo(scan, "acme/shared-beta")
    plan = plan_delete([beta], cache_root=mr.hf_root)
    kept = [Path(b) for b in plan.kept_shared_blobs]
    assert kept, "the shared blob must be kept (refcount 2 → 1)"
    result = execute_delete(plan, confirmed=True)
    assert result.errors == []
    assert not (mr.hf_root / "models--acme--shared-beta").exists()
    for b in kept:
        assert b.is_file()
    _, scan2 = _discover_and_scan(mr, cfg=cfg)
    alpha = by_repo(scan2, "acme/shared-alpha")
    assert alpha.state is CacheState.COMPLETE, alpha.problems
    assert alpha.size_shared == 0
    assert "acme/shared-beta" not in {m.repo_id for m in scan2.models}

    # -- 3. Move & Symlink an Unsloth model to COLD --------------------------- #
    un_model = by_repo(scan2, "unsloth/Llama-3.2-3B-Instruct")
    plan = preflight_move(un_model, cold, MoveStyle.SYMLINK, scan2, cfg)
    result = execute_move(plan)
    dest = Path(plan.dest_model_dir)
    assert result.dest_model_dir == dest
    assert dest == cold / "unsloth" / "Llama-3.2-3B-Instruct"
    assert (dest / "config.json").is_file()
    assert (dest / "Llama-3.2-3B-Q4_K_M.gguf").is_file()
    # flattened: real files only, no symlinks inside the destination
    assert all(not p.is_symlink() for p in dest.rglob("*"))
    src_dir = mr.unsloth_root / "unsloth" / "Llama-3.2-3B-Instruct"
    assert src_dir.is_symlink() and os.readlink(src_dir) == str(dest)

    _, scan3 = _discover_and_scan(mr, cfg=cfg)
    moved = by_repo(scan3, "unsloth/Llama-3.2-3B-Instruct")
    assert moved.state is CacheState.COMPLETE, moved.problems
    assert moved.storage_tier is StorageTier.COLD
    assert moved.external_symlink is True
    assert moved.root_kind is RootKind.UNSLOTH

    # -- 4. Prune & Move the LM Studio complete model -------------------------- #
    archive = tmp_path / "archive"
    archive.mkdir()
    lm_model = by_repo(scan3, "lmstudio-community/Qwen3-8B-GGUF")
    lm_dir = Path(lm_model.path)
    plan = preflight_move(lm_model, archive, MoveStyle.PRUNE, scan3, cfg)
    result = execute_move(plan)
    prune_dest = Path(plan.dest_model_dir)
    assert prune_dest == archive / "lmstudio-community" / "Qwen3-8B-GGUF"
    assert not lm_dir.exists(), "Prune & Move detaches the model from the tree"
    assert (prune_dest / "Qwen3-8B-Q4_K_M.gguf").is_file()
    assert (prune_dest / "model.yaml").is_file()

    # -- 5. final rescan: every remaining model reflects the operations -------- #
    _, scan4 = _discover_and_scan(mr, cfg=cfg)
    repos = {m.repo_id for m in scan4.models}
    assert "lmstudio-community/Qwen3-8B-GGUF" not in repos
    assert "lmstudio-community/Half-GGUF" not in repos
    assert "acme/shared-beta" not in repos
    assert {"acme/shared-alpha", "acme/partial-model", "acme/external-model",
            "unsloth/Llama-3.2-3B-Instruct", "Llama-3.2-1B-Instruct",
            "flat-model", "acme/pub-model"} <= repos
    lm_root = next(r for r in scan4.roots if r.kind is RootKind.LMSTUDIO)
    assert lm_root.model_count == 0


def test_multi_root_redownload_only_hf_root_partial(multi_root_home, qapp, monkeypatch):
    """Req. 8 — redownload only the HF-root PARTIAL model (download mocked)."""
    import hf_analyst.operations as op_module
    from hf_analyst.models import RootKind
    from hf_analyst.ui.main_window import MainWindow

    mr = multi_root_home
    _roots, scan = _discover_and_scan(mr)

    hf_partial = next(m for m in scan.models if m.repo_id == "acme/partial-model")
    lm_partial = next(m for m in scan.models if m.repo_id == "lmstudio-community/Half-GGUF")
    assert hf_partial.state is CacheState.PARTIAL
    assert lm_partial.state is CacheState.PARTIAL

    calls: list[dict] = []

    def fake_snapshot_download(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        calls.append({"repo_id": repo_id, "cache_dir": cache_dir})
        assert repo_id == "acme/partial-model", "only the HF-root partial is eligible"
        model_dir = Path(cache_dir) / "models--acme--partial-model"
        for p in (model_dir / "blobs").glob("*.incomplete"):
            p.unlink()
        lock_dir = Path(cache_dir) / ".locks" / "models--acme--partial-model"
        if lock_dir.is_dir():
            for p in lock_dir.glob("*.lock"):
                p.unlink()

    monkeypatch.setattr(op_module, "snapshot_download", fake_snapshot_download)

    # MainWindow eligibility: HF-layout PARTIAL yes, LM Studio PARTIAL no
    w = MainWindow(mr.config, config_path=tmp_path_config(mr), run_roots=_roots)
    try:
        w.apply_scan(scan)
        assert w._redownload_eligible(hf_partial) is True
        assert w._redownload_eligible(lm_partial) is False
        w.source_model.set_checked([hf_partial.repo_id, lm_partial.repo_id])
        assert w.act_redownload.isEnabled()      # the HF partial is eligible
    finally:
        w.close()

    # direct engine call (mocked download) → rescan shows the model COMPLETE
    res = op_module.redownload("acme/partial-model", mr.hf_root)
    assert res.error is None
    assert calls == [{"repo_id": "acme/partial-model", "cache_dir": str(mr.hf_root)}]
    _, scan2 = _discover_and_scan(mr)
    done = next(m for m in scan2.models if m.repo_id == "acme/partial-model")
    assert done.state is CacheState.COMPLETE, done.problems
    # the LM Studio partial was never touched and stays PARTIAL
    lm_after = next(m for m in scan2.models
                    if m.repo_id == "lmstudio-community/Half-GGUF")
    assert lm_after.state is CacheState.PARTIAL
    assert lm_after.root_kind is RootKind.LMSTUDIO


def tmp_path_config(mr):
    return mr.home.parent / "config.json"


def test_multi_root_readonly_root_gating(qapp, multi_root_home):
    """Req. 8 — a read-only tree disables move/delete for its models only."""
    from hf_analyst.models import RootKind
    from hf_analyst.ui.main_window import MainWindow

    mr = multi_root_home
    ro_table = MountTable(entries=[MountInfo(
        device="/dev/sdz1", mountpoint=mr.external_hf_root, fstype="ext4",
        options=("ro",), read_only=True,
    )])
    roots, scan = _discover_and_scan(mr, mounts=ro_table)
    ext_root = next(r for r in scan.roots if r.kind is RootKind.HF_CACHE_EXTERNAL)
    assert ext_root.read_only is True
    assert next(r for r in scan.roots if r.kind is RootKind.HF_CACHE).read_only is False

    w = MainWindow(mr.config, config_path=tmp_path_config(mr), run_roots=roots)
    try:
        w.apply_scan(scan)
        w.source_model.set_checked(["acme/external-model"])
        assert w.checked_models()
        assert not w.act_move_hot.isEnabled()
        assert not w.act_move_cold.isEnabled()
        assert not w.act_delete.isEnabled()
        assert not w.act_redownload.isEnabled()
        assert "read-only" in w.statusBar().currentMessage().lower()
        # a model on a writable tree is still actionable
        w.source_model.set_checked(["acme/shared-alpha"])
        assert w.act_move_hot.isEnabled()
        assert w.act_delete.isEnabled()
    finally:
        w.close()


def test_multi_root_journal_recovery_two_hf_roots(qapp, multi_root_home):
    """Req. 8 — startup journal recovery sweeps both HF-layout roots."""
    from hf_analyst.models import RootKind
    from hf_analyst.ui.main_window import MainWindow

    mr = multi_root_home
    cold = mr.home.parent / "recovery_cold"
    cold.mkdir(parents=True, exist_ok=True)
    cfg = mr.config
    cfg.cold_storage_path = str(cold)

    targets = {}
    for root_path, name in ((mr.hf_root, "models--acme--crashed"),
                            (mr.external_hf_root, "models--acme--crashed-ext")):
        target = cold / "acme" / name
        (target / "blobs").mkdir(parents=True, exist_ok=True)
        (target / "blobs" / "deadbeef").write_bytes(b"data")
        link = root_path / name
        os.symlink(str(target), link)
        old = root_path / f"{name}.hfmove-old-12345"
        old.mkdir()
        (old / "leftover").write_text("stale copy")
        targets[root_path] = (link, target, old)

    roots, _scan = _discover_and_scan(mr, cfg=cfg)
    assert [r.kind for r in roots].count(RootKind.HF_CACHE) == 1
    assert any(r.kind is RootKind.HF_CACHE_EXTERNAL for r in roots)

    w = MainWindow(cfg, config_path=tmp_path_config(mr), run_roots=roots)
    try:
        actions = w.recovered_move_actions
        assert sum(1 for a in actions if a["action"] == "removed_old_dir") == 2
        for root_path, (link, target, old) in targets.items():
            assert not old.exists(), f"stale dir under {root_path} must be removed"
            assert link.is_symlink() and link.resolve() == target
        assert "Recovered" in w.statusBar().currentMessage()
    finally:
        w.close()


def test_report_script_renders_multi_root_cache(multi_root_home, tmp_path):
    """Req. 5 — the report renders a Cache trees table + per-tree model tables."""
    mr = multi_root_home
    out = tmp_path / "report.md"
    xdg = tmp_path / "xdg"
    (xdg / "hf-cache-analyst").mkdir(parents=True)
    (xdg / "hf-cache-analyst" / "config.json").write_text(
        json.dumps(mr.config.to_dict()), encoding="utf-8"
    )
    env = dict(
        os.environ,
        HOME=str(mr.home),
        XDG_CONFIG_HOME=str(xdg),
    )
    for var in ("HF_HUB_CACHE", "HF_HOME", "HUGGINGFACE_HUB_CACHE", "XDG_CACHE_HOME",
                "UNSLOTH_STUDIO_HOME", "STUDIO_HOME", "UNSLOTH_HOME"):
        env.pop(var, None)
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "report_real_cache.py"),
         "--out", str(out)],
        capture_output=True, text=True, timeout=120, cwd=str(REPO_ROOT), env=env,
    )
    assert proc.returncode == 0, proc.stderr
    text = out.read_text(encoding="utf-8")
    assert "## Cache trees" in text
    assert "| Tree | Kind | Path | Source | Layout | Models | Unique | Logical | RO | Warnings |" in text
    for kind in ("hf_cache", "unsloth", "lmstudio", "hf_cache_external", "models_folder"):
        assert f"| {kind} |" in text, kind
    assert "Hugging Face cache" in text and "LM Studio models" in text
    assert "`lmstudio-community/Qwen3-8B-GGUF`" in text
    assert "`acme/shared-alpha`" in text
    assert "| Models | 10 |" in text
    assert "Shared blobs (refcount > 1)" in text
    assert "| Tree | Repository | State |" in text
    # read-only generation: the fixture trees are unchanged (mtime/size snapshot)
    before = {str(p): stat_tree(p) for p in (
        mr.hf_root, mr.unsloth_root, mr.lmstudio_root,
        mr.external_hf_root, mr.generic_root,
    )}
    proc2 = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "report_real_cache.py"),
         "--out", str(out)],
        capture_output=True, text=True, timeout=120, cwd=str(REPO_ROOT), env=env,
    )
    assert proc2.returncode == 0, proc2.stderr
    for p, snap in before.items():
        assert stat_tree(Path(p)) == snap


# --------------------------------------------------------------------------- #
# SP-15 req. 9 — live read-only checks (never mutates the live cache)
# --------------------------------------------------------------------------- #
def test_live_multi_root_scan_is_read_only(real_cache):
    """discover_roots + scan_roots on the real home; live cache unchanged."""
    from hf_analyst.models import RootKind
    from hf_analyst.multiscan import scan_roots
    from hf_analyst.roots import discover_roots

    before = stat_tree(real_cache)
    roots = discover_roots(Config())
    scan = scan_roots(roots, config=Config())
    assert any(r.kind is RootKind.HF_CACHE for r in scan.roots)
    hf_root = next(r for r in scan.roots if r.kind is RootKind.HF_CACHE)
    assert Path(hf_root.real_path or hf_root.path).resolve() == real_cache.resolve()
    assert len(scan.models) == 4
    assert all(m.state is CacheState.COMPLETE for m in scan.models)
    single = scan_cache(real_cache)
    assert scan.total_unique_bytes == single.total_unique_bytes
    assert scan.total_logical_bytes == single.total_logical_bytes
    assert stat_tree(real_cache) == before, "live cache must stay untouched"


def test_live_scan_only_json_has_roots(real_cache, tmp_path):
    """--scan-only JSON carries `roots` with the live HF tree; --cache still works."""
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    env = dict(os.environ, XDG_CONFIG_HOME=str(xdg))
    proc = subprocess.run(
        [sys.executable, "-m", "hf_analyst", "--scan-only"],
        capture_output=True, text=True, timeout=60, cwd=str(REPO_ROOT), env=env,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert "roots" in data and data["roots"]
    hf_roots = [r for r in data["roots"] if r["kind"] == "hf_cache"]
    assert hf_roots, data["roots"]
    assert Path(hf_roots[0]["real_path"] or hf_roots[0]["path"]).resolve() == real_cache.resolve()
    assert len(data["models"]) == 4
    assert all("root_id" in m and "root_kind" in m and "layout" in m
               for m in data["models"])

    # legacy --cache path still emits the old keys + the single root entry
    proc2 = subprocess.run(
        [sys.executable, "-m", "hf_analyst", "--scan-only", "--cache", str(real_cache)],
        capture_output=True, text=True, timeout=60, cwd=str(REPO_ROOT), env=env,
    )
    assert proc2.returncode == 0, proc2.stderr
    data2 = json.loads(proc2.stdout)
    assert Path(data2["cache_root"]) == real_cache
    assert data2["source"] == "argument"
    assert len(data2["models"]) == 4
    assert len(data2["roots"]) == 1
    assert data2["total_unique_bytes"] == data["total_unique_bytes"]


def test_live_self_test_exits_zero(real_cache, tmp_path):
    """--self-test on the live cache logs roots=… models=4 and exits 0."""
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen",
               XDG_CONFIG_HOME=str(xdg))
    before = stat_tree(real_cache)
    proc = subprocess.run(
        [sys.executable, "-m", "hf_analyst", "--self-test"],
        capture_output=True, text=True, timeout=60, cwd=str(REPO_ROOT), env=env,
    )
    assert proc.returncode == 0, proc.stderr
    first = next(line for line in proc.stdout.splitlines()
                 if line.startswith("[self-test] roots="))
    assert "roots=" in first and "models=4" in first and "complete=4" in first
    assert any(line.startswith("[self-test]   root=") and "kind=hf_cache" in line
               for line in proc.stdout.splitlines())
    assert stat_tree(real_cache) == before


# --------------------------------------------------------------------------- #
# SP-15 req. 10 — performance smoke & scan boundaries
# --------------------------------------------------------------------------- #
def test_performance_smoke_live_and_synthetic(real_cache, tmp_path):
    from hf_analyst.multiscan import scan_roots
    from hf_analyst.roots import discover_roots, make_root
    from hf_analyst.scanner import scan_cache

    # discovery of the live home is fast
    t0 = time.perf_counter()
    roots = discover_roots(Config())
    discovery_s = time.perf_counter() - t0
    assert discovery_s < 0.5, f"live discovery took {discovery_s:.3f}s"

    # live HF root scan is fast
    t0 = time.perf_counter()
    scan = scan_cache(real_cache)
    scan_s = time.perf_counter() - t0
    assert len(scan.models) == 4
    assert scan_s < 0.5, f"live HF scan took {scan_s:.3f}s"

    # synthetic folder root: 100 model dirs / 1 000 files
    folder = tmp_path / "many_models"
    for i in range(100):
        model_dir = folder / f"publisher{i % 5}" / f"model-{i:03d}"
        model_dir.mkdir(parents=True)
        for j in range(10):
            (model_dir / f"part-{j:02d}.gguf").write_bytes(b"x" * 16)
    decoy = tmp_path / "outside" / "decoy-model"
    decoy.mkdir(parents=True)
    (decoy / "weights.gguf").write_bytes(b"y" * 32)

    root = make_root(RootKind.MODELS_FOLDER, folder, label="Many", source="test")
    t0 = time.perf_counter()
    big = scan_roots([root], config=Config(), mounts=MountTable())
    folder_s = time.perf_counter() - t0
    assert len(big.models) == 100
    assert folder_s < 2.0, f"100-model folder scan took {folder_s:.3f}s"
    # no traversal outside the configured root
    folder_resolved = folder.resolve()
    for m in big.models:
        p = Path(m.path).resolve()
        assert p == folder_resolved or folder_resolved in p.parents, p
        assert p != decoy.resolve() and decoy.resolve() not in p.parents
    assert not any("decoy" in m.repo_id for m in big.models)


class _CancelOnFirstPoll:
    def __init__(self) -> None:
        self.calls = 0

    def raise_if_cancelled(self) -> None:
        self.calls += 1
        raise Cancelled()


def test_cancel_token_stops_multi_root_scan_between_roots(multi_root_home):
    from hf_analyst.models import Cancelled

    mr = multi_root_home
    roots = discover_roots(mr.config, env=mr.env, home=mr.home, mounts=MountTable())
    token = _CancelOnFirstPoll()
    with pytest.raises(Cancelled):
        scan_roots(roots, config=mr.config, mounts=MountTable(), cancel=token)
    assert token.calls == 1
