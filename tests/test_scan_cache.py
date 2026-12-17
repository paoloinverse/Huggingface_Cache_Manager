"""SP-04 req. 9–15 — sizes, scan_model/scan_cache integration, CLI dump, never-raise."""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

import pytest

from hf_analyst.config import Config
from hf_analyst.models import (
    BlobRef,
    CacheScan,
    CacheState,
    FileEntry,
    LinkStatus,
    SymlinkChain,
)
from hf_analyst.scanner import (
    LOCK_STALE_S,
    compute_sizes,
    format_bytes,
    scan_cache,
    scan_model,
)


# --------------------------------------------------------------------------- #
# helpers — implementation-independent ground truth for blob bytes
# --------------------------------------------------------------------------- #
def walk_blob_bytes(root: Path) -> int:
    """Sum of st_size over every distinct real blob file under the cache.

    Mirrors req. 10's rule set (hub store + model blobs, sidecars and markers
    excluded, symlink targets resolved once via realpath) without using the
    scanner itself — used for the exact/synthetic checks and the live-cache
    ≤1 % acceptance.
    """
    seen: dict[str, int] = {}

    def add(p: Path) -> None:
        rp = os.path.realpath(p)
        try:
            seen[rp] = os.stat(rp).st_size
        except OSError:
            pass

    store = root / "blobs"
    if store.is_dir():
        for sub in sorted(store.iterdir()):
            if sub.is_dir():
                for f in sorted(sub.iterdir()):
                    if not (f.name.endswith(".refs") or f.name.endswith(".lock")) and f.is_file():
                        add(f)
    for md in sorted(root.glob("models--*")):
        bd = md / "blobs"
        if bd.is_dir():
            for f in sorted(bd.iterdir()):
                if not (f.name.endswith(".refs") or f.name.endswith(".lock")):
                    add(f)
    return sum(seen.values())


def model_by_repo(scan, repo_id):
    return next(m for m in scan.models if m.repo_id == repo_id)


# --------------------------------------------------------------------------- #
# req. 9 — compute_sizes unit behaviour (no filesystem needed)
# --------------------------------------------------------------------------- #
def test_compute_sizes_dedup_shared_broken():
    x = Path("/hub/blobs/aa/" + "11" * 32)
    y = Path("/hub/blobs/bb/" + "22" * 32)
    gone = Path("/hub/models--a--b/blobs/dead")
    index = {
        x: BlobRef(path=x, size=100, refcount=2, shared=True),
        y: BlobRef(path=y, size=50, refcount=1),
    }

    def entry(target: Path, exists: bool, status: LinkStatus) -> FileEntry:
        return FileEntry(
            rel_path=target.name,
            chain=SymlinkChain(final_target=target, final_exists=exists, status=status),
            size=0,
        )

    files = [
        entry(x, True, LinkStatus.SYMLINK),
        entry(x, True, LinkStatus.CASCADED),   # same blob via another commit — once only
        entry(y, True, LinkStatus.REAL),
        entry(gone, False, LinkStatus.BROKEN),  # contributes 0
    ]
    assert compute_sizes(files, index) == (150, 100, 50)


def test_compute_sizes_falls_back_to_entry_size_without_index():
    t = Path("/elsewhere/blob")
    f = FileEntry(
        rel_path="b.gguf", size=42,
        chain=SymlinkChain(final_target=t, final_exists=True, status=LinkStatus.CASCADED),
    )
    assert compute_sizes([f], {}) == (42, 0, 42)


# --------------------------------------------------------------------------- #
# req. 12 — format_bytes table
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "n,expected",
    [
        (0, "0 B"),
        (1, "1 B"),
        (512, "512 B"),
        (1023, "1023 B"),
        (1024, "1.0 KiB"),
        (1536, "1.5 KiB"),
        (5 * 1024**2, "5.0 MiB"),
        (int(2.5 * 1024**3), "2.5 GiB"),
        (1024**4, "1.0 TiB"),
        (3 * 1024**5, "3072.0 TiB"),  # capped at TiB per req. 12's unit list
    ],
)
def test_format_bytes(n, expected):
    assert format_bytes(n) == expected


# --------------------------------------------------------------------------- #
# classic cache — acceptance: FP16/BF16 from config.json, exact unique bytes
# --------------------------------------------------------------------------- #
def test_classic_cache_scan(classic_cache):
    scan = scan_cache(classic_cache.root)
    assert scan.source == "argument"
    assert [m.repo_id for m in scan.models] == ["acme/tiny-bert", "acme/tiny-gpt"]  # sorted, lower()
    bert = model_by_repo(scan, "acme/tiny-bert")
    gpt = model_by_repo(scan, "acme/tiny-gpt")
    assert bert.state is CacheState.COMPLETE and gpt.state is CacheState.COMPLETE
    assert bert.primary_quant == "FP16"   # config.json torch_dtype float16 (acceptance)
    assert gpt.primary_quant == "BF16"    # bfloat16
    assert bert.quantizations == ["FP16"] and gpt.quantizations == ["BF16"]
    assert bert.size_shared == 0 and gpt.size_shared == 0        # nothing shared here
    assert bert.size_exclusive == bert.size_logical > 0
    assert scan.hub_blobs == []            # classic layout has no hub store
    assert scan.total_unique_bytes == walk_blob_bytes(classic_cache.root)   # exact
    assert scan.total_logical_bytes == sum(m.size_logical for m in scan.models)
    assert scan.warnings == []
    assert scan.scanned_at is not None and scan.duration_s is not None and scan.duration_s >= 0


# --------------------------------------------------------------------------- #
# shared-blob layout — cascade tracing feeds the size accounting (req. 9–11)
# --------------------------------------------------------------------------- #
def test_shared_blob_cache_accounting(shared_blob_cache):
    scan = scan_cache(shared_blob_cache.root)
    assert [m.repo_id for m in scan.models] == [
        "nokeepai/Qwen4-35B-A3B-Unbound-GGUF",   # sorted by repo_id.lower()
        "unsloth/bge-small-en-v1.5",
        "unsloth/Qwen4-35B-A3B-GGUF",
    ]
    qwen = model_by_repo(scan, "unsloth/Qwen4-35B-A3B-GGUF")
    nokeep = model_by_repo(scan, "nokeepai/Qwen4-35B-A3B-Unbound-GGUF")
    bge = model_by_repo(scan, "unsloth/bge-small-en-v1.5")

    # the one shared blob is accounted in BOTH models' size_shared…
    assert qwen.size_shared > 0 and nokeep.size_shared > 0
    assert len(qwen.shared_blobs) == 1 and qwen.shared_blobs == nokeep.shared_blobs
    # …while logical/exclusive stay consistent per model.
    for m in (qwen, nokeep, bge):
        assert m.size_exclusive == m.size_logical - m.size_shared >= 0
    assert qwen.size_logical > qwen.size_shared   # shards + mmproj + MTP are exclusive

    # hub store facts (shared layout): the marker/refs sidecars never became blobs
    assert scan.hub_blobs and all(b.is_hub_blob for b in scan.hub_blobs)
    assert scan.total_unique_bytes == walk_blob_bytes(shared_blob_cache.root)
    # logical counts the shared blob per model → strictly larger than unique here
    assert scan.total_logical_bytes > scan.total_unique_bytes


def test_shared_blob_cache_states(shared_blob_cache):
    """Fixture locks are fresh (<60 s) → ACTIVE by ADL-19 → PARTIAL, not COMPLETE."""
    scan = scan_cache(shared_blob_cache.root)
    qwen = model_by_repo(scan, "unsloth/Qwen4-35B-A3B-GGUF")
    nokeep = model_by_repo(scan, "nokeepai/Qwen4-35B-A3B-Unbound-GGUF")
    bge = model_by_repo(scan, "unsloth/bge-small-en-v1.5")
    for m in (qwen, nokeep):
        assert m.state is CacheState.PARTIAL
        assert any(p.startswith("download lock present:") for p in m.problems)
        assert m.lock_files and not m.stale_locks
    assert bge.state is CacheState.COMPLETE     # no locks, healthy classic model
    assert bge.primary_quant == "FP32"          # config torch_dtype float32


# --------------------------------------------------------------------------- #
# gguf cache — acceptance: Q8_0 detected; mmproj BF16 recorded per-file only
# --------------------------------------------------------------------------- #
def test_gguf_cache_quants(gguf_cache):
    scan = scan_cache(gguf_cache.root)
    m = scan.models[0]
    assert m.repo_id == "unsloth/Qwen4-35B-A3B-GGUF"
    by_rel = {f.rel_path: f for f in m.files}
    mmproj = next(f for rel, f in by_rel.items() if rel.endswith("mmproj-BF16.gguf"))
    assert mmproj.quant == "BF16" and mmproj.is_weight       # req. 5: recorded per-file…
    shard = next(f for rel, f in by_rel.items() if "Q8_0-00001" in rel)
    assert shard.quant == "Q8_0"
    assert m.quantizations == ["Q8_0"]      # …but excluded from the model list (non-mmproj exists)
    assert m.primary_quant == "Q8_0"        # largest weight file carries Q8_0
    assert m.state is CacheState.COMPLETE   # fixture has no locks / incompletes


# --------------------------------------------------------------------------- #
# partial & broken caches — acceptance rows for req. 1 rules 3 and 6
# --------------------------------------------------------------------------- #
def test_partial_cache_scan(partial_cache):
    scan = scan_cache(partial_cache.root)
    m = scan.models[0]
    assert m.state is CacheState.PARTIAL
    assert any(p.startswith("incomplete download:") for p in m.problems)
    assert m.incomplete_files and all(n.endswith(".incomplete") for n in m.incomplete_files)


def test_broken_cache_scan(broken_cache):
    scan = scan_cache(broken_cache.root)
    m = scan.models[0]
    assert m.state is CacheState.ABORTED
    assert any(p.startswith("broken symlink:") and "missing.safetensors" in p for p in m.problems)


# --------------------------------------------------------------------------- #
# external (Move & Symlink-shaped) model — tier via config, symlink flag
# --------------------------------------------------------------------------- #
def test_external_model_cache_cold_tier(external_model_cache):
    cold_dir = external_model_cache.root.parent / "cold"
    cfg = Config(cold_storage_path=str(cold_dir))
    scan = scan_cache(external_model_cache.root, config=cfg)
    m = scan.models[0]
    assert m.external_symlink is True
    assert m.real_path == cold_dir / m.dirname
    assert m.storage_tier.value == "cold"      # acceptance: tier COLD when config points at target
    assert m.state is CacheState.COMPLETE
    assert m.size_logical > 0 and m.size_shared == 0   # classic blobs inside the cold dir


# --------------------------------------------------------------------------- #
# scan_model details — stale locks informational, fresh lock PARTIAL (req. 3)
# --------------------------------------------------------------------------- #
def test_scan_model_stale_locks_are_informational(classic_cache):
    m = classic_cache.model("acme/tiny-bert")
    locks_dir = classic_cache.root / ".locks" / m.dirname
    locks_dir.mkdir(parents=True)
    lock = locks_dir / "leftover.lock"
    lock.write_text("")
    old = time.time() - LOCK_STALE_S - 3600
    os.utime(lock, (old, old))
    entry = scan_model(m.path)
    assert str(lock) in entry.lock_files
    assert str(lock) in entry.stale_locks       # req. 3: exposed separately…
    assert entry.state is CacheState.COMPLETE   # …without changing the state


def test_scan_model_fresh_lock_partial(classic_cache):
    m = classic_cache.model("acme/tiny-gpt")
    lock_path = classic_cache.root / ".locks" / m.dirname / "dl.lock"
    lock_path.parent.mkdir(parents=True)
    lock_path.write_text("")                     # fresh mtime → active (ADL-19)
    entry = scan_model(m.path)
    assert entry.state is CacheState.PARTIAL
    assert any(p.startswith("download lock present: dl.lock") for p in entry.problems)


def test_scan_model_logs_per_model_info(caplog, classic_cache):
    with caplog.at_level(logging.DEBUG, logger="hf_analyst.scanner"):
        scan_cache(classic_cache.root)
    infos = [r.getMessage() for r in caplog.records
             if r.levelno == logging.INFO and "acme/tiny-bert" in r.getMessage()]
    assert infos, "req. 15: one INFO line per model with repo_id/state/sizes/hops"
    joined = " ".join(infos)
    assert "state=complete" in joined and "logical=" in joined and "hops=" in joined
    debugs = [r.getMessage() for r in caplog.records
              if r.levelno == logging.DEBUG and "model.safetensors" in r.getMessage()]
    assert debugs, "req. 15: DEBUG per file"


# --------------------------------------------------------------------------- #
# req. 13 — never raises
# --------------------------------------------------------------------------- #
def test_one_bad_model_does_not_sink_the_scan(monkeypatch, classic_cache):
    from hf_analyst import scanner

    def boom(*args, **kwargs):
        raise OSError("simulated per-model failure")

    monkeypatch.setattr(scanner, "scan_model", boom)
    scan = scan_cache(classic_cache.root)          # must not raise
    assert len(scan.models) == 2                   # stub rows stay visible in the UI
    assert all(m.state is CacheState.UNKNOWN for m in scan.models)
    assert {m.repo_id for m in scan.models} == {"acme/tiny-bert", "acme/tiny-gpt"}
    assert any("model scan failed" in w and "OSError" in w for w in scan.warnings)


def test_unexpected_error_returns_empty_scan(monkeypatch, classic_cache):
    from hf_analyst import scanner

    def boom(*args, **kwargs):
        raise ValueError("simulated catastrophe")

    monkeypatch.setattr(scanner, "probe_cache_root", boom)
    scan = scan_cache(classic_cache.root)          # must not raise
    assert scan.models == [] and scan.hub_blobs == []
    assert len(scan.warnings) == 1
    assert scan.warnings[0].startswith("scan aborted by unexpected error: ValueError")
    assert scan.scanned_at is not None and scan.duration_s is not None


def test_missing_root_is_an_empty_scan_not_a_raise(tmp_path):
    scan = scan_cache(tmp_path / "nowhere")
    assert scan.models == [] and scan.warnings     # probe reports the missing root
    assert any("does not exist" in w for w in scan.warnings)


# --------------------------------------------------------------------------- #
# JSON round-trip (CacheScan.to_json / from_json incl. stale_locks field)
# --------------------------------------------------------------------------- #
def test_scan_json_round_trip(classic_cache):
    scan = scan_cache(classic_cache.root)
    restored = CacheScan.from_json(scan.to_json())
    assert restored.to_dict() == scan.to_dict()
    payload = json.loads(scan.to_json())
    assert "stale_locks" in payload["models"][0]   # ADL-18 field survives the wire
    assert payload["source"] == "argument"


# --------------------------------------------------------------------------- #
# req. 14 — python -m hf_analyst.scan prints CacheScan.to_json()
# --------------------------------------------------------------------------- #
def test_cli_module_prints_json(capsys, classic_cache):
    from hf_analyst import scan as scan_cli

    rc = scan_cli.main([str(classic_cache.root)])
    out = capsys.readouterr().out
    data = json.loads(out)
    assert rc == 0
    assert data["cache_root"] == str(classic_cache.root)
    assert len(data["models"]) == 2


def test_cli_discovers_root_from_env(capsys, monkeypatch, classic_cache):
    from hf_analyst import scan as scan_cli

    monkeypatch.setenv("HF_HUB_CACHE", str(classic_cache.root))
    rc = scan_cli.main([])
    data = json.loads(capsys.readouterr().out)
    assert rc == 0 and data["source"] == "env:HF_HUB_CACHE"


def test_cli_accepts_json_flag(capsys, classic_cache):
    from hf_analyst import scan as scan_cli

    rc = scan_cli.main(["--json", str(classic_cache.root)])
    assert rc == 0 and json.loads(capsys.readouterr().out)["source"] == "argument"


# --------------------------------------------------------------------------- #
# live cache (read-only) — the M3 acceptance criteria
# --------------------------------------------------------------------------- #
pytestmark_realcache = pytest.mark.realcache

@pytestmark_realcache
def test_realcache_all_complete_and_fast(real_cache):
    t0 = time.perf_counter()
    scan = scan_cache(real_cache)
    assert len(scan.models) == 4                      # acceptance row
    assert all(m.state is CacheState.COMPLETE for m in scan.models)
    assert all(m.problems == [] for m in scan.models)
    assert scan.warnings == []
    repos = [m.repo_id.lower() for m in scan.models]
    assert repos == sorted(repos)                     # sorted by repo_id.lower()
    assert time.perf_counter() - t0 < 3.0 and (scan.duration_s or 99) < 3.0   # < 3 s


@pytestmark_realcache
def test_realcache_shared_blob_accounted_twice(real_cache):
    scan = scan_cache(real_cache)
    shared_names = {name for m in scan.models for name in m.shared_blobs}
    assert shared_names, "live cache must expose its cross-model blob"
    sharers = [m.repo_id for m in scan.models if any(n in m.shared_blobs for n in shared_names)]
    assert len(sharers) >= 2                          # the 537fac73/18ed0d06 pair
    for m in scan.models:
        assert m.size_shared > 0 or m.repo_id not in sharers
    # ids are shown as the hub-store blob name (index key), per SP-03 handoff note
    assert all(len(n) == 64 and n.isalnum() for n in shared_names)


@pytestmark_realcache
def test_realcache_unique_bytes_within_one_percent(real_cache):
    scan = scan_cache(real_cache)
    truth = walk_blob_bytes(real_cache)               # Python sums, not shell du (risk note)
    assert truth > 100 * 2**30                        # sanity: it really is the ~121 GB cache
    diff = abs(scan.total_unique_bytes - truth) / truth
    assert diff <= 0.01, f"unique bytes off by {diff:.4%}"
    assert scan.total_logical_bytes >= scan.total_unique_bytes   # shared blob counted per model


@pytestmark_realcache
def test_realcache_quants_sensible(real_cache):
    scan = scan_cache(real_cache)
    for m in scan.models:
        assert m.primary_quant and m.quantizations, f"{m.repo_id} must expose quants"
    gguf_models = [m for m in scan.models if any(f.rel_path.endswith(".gguf") for f in m.files)]
    assert gguf_models                                # the live cache has GGUF repos
    for m in gguf_models:
        assert all(q != "unknown" for q in m.quantizations)
