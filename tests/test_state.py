"""SP-04 req. 1–3 — state classifier: every precedence row, individually and in conflict."""
from __future__ import annotations

import fcntl
import os
import time
from pathlib import Path

import pytest

from hf_analyst.models import CacheState, FileEntry, LinkStatus, SymlinkChain
from hf_analyst.scanner import classify_state, resolve_snapshot_entries
from tests.conftest import build_model


def _bare_model(tmp_path: Path, *, org: str = "acme", name: str = "m") -> Path:
    d = tmp_path / f"models--{org}--{name}"
    d.mkdir(parents=True)
    return d


def _ch(status: LinkStatus, rel: str = "f.gguf") -> SymlinkChain:
    return SymlinkChain(start=Path("/somewhere/snapshots/c") / rel, status=status)


# --------------------------------------------------------------------------- #
# rule 1 — unreadable directory
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores chmod")
def test_rule1_unreadable_model_dir(tmp_path):
    root = tmp_path / "hub"
    root.mkdir()
    m = build_model(root, "acme", "locked-out", {"model.gguf": b"w" * 8})
    os.chmod(m.path, 0o000)
    try:
        state, problems = classify_state(m.path)
        assert state is CacheState.ABORTED
        assert problems and problems[0].startswith("unreadable model directory")
    finally:
        os.chmod(m.path, 0o755)


def test_rule1_missing_dir_is_unreadable_not_a_crash(tmp_path):
    state, problems = classify_state(tmp_path / "models--acme--nope")
    assert state is CacheState.ABORTED
    assert problems[0].startswith("unreadable model directory")


# --------------------------------------------------------------------------- #
# rule 2 — LOOP / DENIED chains (mapping keys and bare-sequence labels)
# --------------------------------------------------------------------------- #
def test_rule2_loop_or_denied_maps_and_sequence(tmp_path):
    d = _bare_model(tmp_path)
    mapping = {"sub/a.gguf": _ch(LinkStatus.LOOP), "b.gguf": _ch(LinkStatus.DENIED)}
    state, problems = classify_state(d, chains=mapping)
    assert state is CacheState.ABORTED
    joined = "\n".join(problems)
    assert f"symlink loop: sub/a.gguf" in joined
    assert "permission denied: b.gguf" in joined

    # sequence form (no keys): falls back to the chain start's basename
    state, problems = classify_state(d, chains=[_ch(LinkStatus.LOOP, "c.gguf")])
    assert state is CacheState.ABORTED
    assert any(p.startswith("symlink loop: c.gguf") for p in problems)


def test_rule2_chain_labels_derive_from_files(tmp_path):
    d = _bare_model(tmp_path)
    files = [FileEntry(rel_path="x/y.gguf", chain=_ch(LinkStatus.BROKEN, "y.gguf"))]
    state, problems = classify_state(d, files=files)  # chains=None -> from files
    assert state is CacheState.ABORTED
    assert any(p == "broken symlink: x/y.gguf" for p in problems)


# --------------------------------------------------------------------------- #
# rule 3 — BROKEN chain (real fixture through the real tracer)
# --------------------------------------------------------------------------- #
def test_rule3_broken_symlink_fixture(broken_cache):
    m = broken_cache.model("acme/broken-links")
    files = resolve_snapshot_entries(m.path)
    state, problems = classify_state(m.path, files=files)
    assert state is CacheState.ABORTED
    assert any(p.startswith("broken symlink:") and "missing.safetensors" in p for p in problems)


# --------------------------------------------------------------------------- #
# rule 4 — refs present but snapshot missing / empty
# --------------------------------------------------------------------------- #
def test_rule4_ref_points_to_missing_snapshot(tmp_path):
    d = _bare_model(tmp_path, name="ghost-ref")
    (d / "refs").mkdir()
    (d / "refs" / "main").write_text("c0ffee0000000000\n")  # no snapshots/ at all
    state, problems = classify_state(d)
    assert state is CacheState.ABORTED
    assert any(p.startswith("ref points to missing snapshot: main=c0ffee000000") for p in problems)


def test_rule4_ref_points_to_empty_snapshot_dir(tmp_path):
    d = _bare_model(tmp_path, name="empty-snap")
    (d / "refs").mkdir()
    (d / "snapshots" / "deadbeef").mkdir(parents=True)  # exists but empty
    (d / "refs" / "main").write_text("deadbeef\n")
    state, _ = classify_state(d)
    assert state is CacheState.ABORTED


# --------------------------------------------------------------------------- #
# rule 5 (+ its note) — foreign directories and bare snapshots/ shells → UNKNOWN
# --------------------------------------------------------------------------- #
def test_rule5_foreign_dirs(tmp_path):
    empty = tmp_path / "models--acme--empty"
    empty.mkdir()
    state, problems = classify_state(empty)
    assert (state, problems) == (CacheState.UNKNOWN, ["not a Hugging Face model directory"])

    with_junk = tmp_path / "models--acme--junk"
    with_junk.mkdir()
    (with_junk / "README.txt").write_text("hello")  # nothing HF-shaped inside
    state, _ = classify_state(with_junk)
    assert state is CacheState.UNKNOWN


def test_rule5_note_empty_snapshots_shell_is_unknown(tmp_path):
    d = _bare_model(tmp_path, name="shell-only")
    (d / "snapshots").mkdir()  # the note: snapshots/ exists but has no commit dirs
    state, problems = classify_state(d)
    assert state is CacheState.UNKNOWN
    assert problems == ["not a Hugging Face model directory"]


# --------------------------------------------------------------------------- #
# rule 6 — incomplete downloads (three attribution sources)
# --------------------------------------------------------------------------- #
def test_rule6_partial_fixture_walks_model_blobs(partial_cache):
    m = partial_cache.model("acme/half-downloaded")
    files = resolve_snapshot_entries(m.path)
    state, problems = classify_state(m.path, files=files)
    assert state is CacheState.PARTIAL
    assert any(p.startswith("incomplete download:") and p.endswith(".incomplete") for p in problems)


def test_rule6_lock_stem_attributes_incomplete_from_index(tmp_path):
    # healthy-looking model, but a lock <sha>.lock ties an indexed incomplete blob to it
    root = tmp_path / "hub"
    root.mkdir()
    m = build_model(root, "acme", "stalled", {"model.safetensors": b"w" * 8})
    elsewhere = tmp_path / "other" / f"{'ab' * 32}.incomplete"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_bytes(b"partial")
    locks_dir = root / ".locks" / m.dirname
    locks_dir.mkdir(parents=True)
    lock = locks_dir / f"{'ab' * 32}.lock"
    lock.write_text("")
    from hf_analyst.models import BlobRef

    index = {elsewhere: BlobRef(path=elsewhere, size=7, is_incomplete=True)}
    state, problems = classify_state(m.path, locks=[lock], blobs=index)
    assert state is CacheState.PARTIAL
    assert any(p.startswith("incomplete download:") for p in problems)


# --------------------------------------------------------------------------- #
# rule 7 — ACTIVE locks only (ADL-19): held or <60 s fresh fire; idle never does
# --------------------------------------------------------------------------- #
def _healthy_model(tmp_path, name="ok"):
    root = tmp_path / f"{name}-hub"
    root.mkdir()
    m = build_model(root, "acme", name, {"config.json": b'{"torch_dtype":"float16"}',
                                         "model.safetensors": b"w" * 8})
    files = resolve_snapshot_entries(m.path)
    return root, m, files


def test_rule7_held_lock_is_active(tmp_path):
    root, m, files = _healthy_model(tmp_path, "held")
    locks_dir = root / ".locks" / m.dirname
    locks_dir.mkdir(parents=True)
    lock = locks_dir / "dl.lock"
    lock.write_text("")
    fd = os.open(lock, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)  # simulate a running downloader holding it
    try:
        state, problems = classify_state(m.path, files=files, locks=[lock])
        assert state is CacheState.PARTIAL
        assert any(p == "download lock present: dl.lock" for p in problems)
    finally:
        os.close(fd)


def test_rule7_fresh_lock_without_held_is_active(tmp_path):
    root, m, files = _healthy_model(tmp_path, "fresh")
    locks_dir = root / ".locks" / m.dirname
    locks_dir.mkdir(parents=True)
    lock = locks_dir / "just-touched.lock"
    lock.write_text("")  # mtime == now → within the 60 s window (ADL-19)
    state, _ = classify_state(m.path, files=files, locks=[lock])
    assert state is CacheState.PARTIAL


def test_rule7_idle_old_lock_does_not_change_state(tmp_path):
    root, m, files = _healthy_model(tmp_path, "idle")
    locks_dir = root / ".locks" / m.dirname
    locks_dir.mkdir(parents=True)
    lock = locks_dir / "leftover.lock"
    lock.write_text("")
    old = time.time() - 25 * 3600
    os.utime(lock, (old, old))  # 25 h old, not held → HF/xet leftover, not an active download
    state, problems = classify_state(m.path, files=files, locks=[lock])
    assert state is CacheState.COMPLETE
    assert problems == []


def test_rule7_only_lock_extension_counts(tmp_path):
    root, m, files = _healthy_model(tmp_path, "json-only")
    stray = root / ".locks" / m.dirname / "studio-main.json"
    stray.parent.mkdir(parents=True)
    stray.write_text("{}")  # not *.lock → listed as bookkeeping, never rule-7 fuel
    state, problems = classify_state(m.path, files=files, locks=[stray])
    assert state is CacheState.COMPLETE and problems == []


# --------------------------------------------------------------------------- #
# rule 8 — blobs but nothing materialised; rule 9 — no weights; rule 10 — COMPLETE
# --------------------------------------------------------------------------- #
def test_rule8_blobs_without_refs_or_snapshots(tmp_path):
    root = tmp_path / "hub"
    root.mkdir()
    m = build_model(root, "acme", "dematerialised", {"model.safetensors": b"w" * 16})
    import shutil

    shutil.rmtree(m.path / "refs")
    shutil.rmtree(m.path / "snapshots")
    state, problems = classify_state(m.path)
    assert state is CacheState.ABORTED
    assert problems == ["empty snapshots directory"]


def test_rule9_no_weight_files(tmp_path):
    root = tmp_path / "hub"
    root.mkdir()
    m = build_model(root, "acme", "docs-only",
                    {"config.json": b'{"torch_dtype": "float16"}', "README.md": b"# hi\n"})
    files = resolve_snapshot_entries(m.path)
    state, problems = classify_state(m.path, files=files)
    assert state is CacheState.ABORTED
    assert problems == ["no weight files found"]


def test_rule10_healthy_model_is_complete(classic_cache):
    m = classic_cache.model("acme/tiny-bert")
    files = resolve_snapshot_entries(m.path)
    state, problems = classify_state(m.path, files=files)
    assert (state, problems) == (CacheState.COMPLETE, [])


# --------------------------------------------------------------------------- #
# precedence conflicts + req. 2 collapse rule
# --------------------------------------------------------------------------- #
def test_broken_outranks_incomplete(tmp_path):
    root = tmp_path / "hub"
    root.mkdir()
    m = build_model(root, "acme", "both-bad", {"model.safetensors": b"w" * 16})
    dangling = m.snapshot_dir / "gone.gguf"
    os.symlink("../../blobs/" + "0" * 40, dangling)
    (m.path / "blobs" / f"{'cd' * 32}.incomplete").write_bytes(b"partial")
    files = resolve_snapshot_entries(m.path)
    state, problems = classify_state(m.path, files=files)
    assert state is CacheState.ABORTED  # rule 3 beats rule 6 — ABORTED wins
    assert any(p.startswith("broken symlink:") for p in problems)
    assert not any("incomplete" in p for p in problems)


def test_problems_collapse_to_five_entries(tmp_path):
    d = _bare_model(tmp_path, name="many-broken")
    chains = [_ch(LinkStatus.BROKEN, f"f{i}.bin") for i in range(8)]
    state, problems = classify_state(d, chains=chains)
    assert state is CacheState.ABORTED
    assert len(problems) == 5
    assert problems[-1] == "\u2026 and 4 more"


def test_problems_exact_five_stay_uncollapsed(tmp_path):
    d = _bare_model(tmp_path, name="five-broken")
    chains = [_ch(LinkStatus.BROKEN, f"f{i}.bin") for i in range(5)]
    _, problems = classify_state(d, chains=chains)
    assert len(problems) == 5 and not problems[-1].startswith("\u2026")
