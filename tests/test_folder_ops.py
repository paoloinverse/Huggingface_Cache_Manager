"""SP-14 acceptance tests — folder-layout operations (move / delete / batch).

Synthetic LM Studio / Unsloth / generic folder roots only (never the live
cache).  HF move/delete behaviour is covered by the SP-08/SP-09 suites which
must keep passing unchanged.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from hf_analyst.folders import scan_models_folder
from hf_analyst.models import (
    Cancelled,
    CacheScan,
    LayoutKind,
    ModelEntry,
    ModelRoot,
    MoveStyle,
    RootKind,
)
from hf_analyst import operations as op_module
from hf_analyst.operations import (
    DeleteBatchResult,
    DeleteBlocked,
    DeleteNotConfirmed,
    JOURNAL_NAME,
    MoveBlocked,
    execute_delete,
    execute_move,
    plan_delete,
    preflight_move,
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
class _Token:
    """Duck-typed cancel token (``raise_if_cancelled`` raises :class:`Cancelled`)."""

    def __init__(self, cancel_after: int = 0):
        self.calls = 0
        self.cancel_after = cancel_after

    def is_cancelled(self) -> bool:
        return self.calls >= self.cancel_after

    def raise_if_cancelled(self) -> None:
        self.calls += 1
        if self.calls > self.cancel_after:
            raise Cancelled("cancelled by test")


def _folder_scan(root: Path, kind: str = "lmstudio") -> CacheScan:
    return scan_models_folder(root, kind=kind)


def _by_repo(scan: CacheScan) -> dict[str, ModelEntry]:
    return {m.repo_id: m for m in scan.models}


def _regular_bytes(path: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path, followlinks=False):
        for fn in files:
            st = os.lstat(os.path.join(dirpath, fn))
            if not os.path.islink(os.path.join(dirpath, fn)):
                total += st.st_size
    return total


# --------------------------------------------------------------------------- #
# fixtures: small LM Studio style folder root
# --------------------------------------------------------------------------- #
@pytest.fixture
def folder_root(tmp_path: Path) -> Path:
    root = tmp_path / "lmstudio" / "models"
    qwen = root / "lmstudio-community" / "Qwen3-8B-GGUF"
    qwen.mkdir(parents=True)
    (qwen / "Qwen3-8B-Q4_K_M.gguf").write_bytes(b"q4km" * 32)   # 128 B
    (qwen / "mmproj-F16.gguf").write_bytes(b"mm" * 8)            # 16 B
    (qwen / "model.yaml").write_text("quantization: Q4_K_M\n", encoding="utf-8")
    other = root / "lmstudio-community" / "Other-GGUF"
    other.mkdir(parents=True)
    (other / "other-Q8_0.gguf").write_bytes(b"o" * 40)           # 40 B
    return root


# --------------------------------------------------------------------------- #
# folder move — SYMLINK
# --------------------------------------------------------------------------- #
def test_folder_move_symlink_flattens_and_links(folder_root, tmp_path):
    scan = _folder_scan(folder_root)
    model = _by_repo(scan)["lmstudio-community/Qwen3-8B-GGUF"]
    dest = tmp_path / "cold"
    dest.mkdir()

    plan = preflight_move(model, dest, MoveStyle.SYMLINK, scan, None)
    assert plan.dest_model_dir == dest / "lmstudio-community" / "Qwen3-8B-GGUF"
    assert plan.total_bytes == 128 + 16 + len("quantization: Q4_K_M\n")
    assert plan.layout is LayoutKind.PUBLISHER_MODEL
    assert plan.root_kind is RootKind.LMSTUDIO
    assert plan.cache_root == folder_root

    result = execute_move(plan)
    assert result.moved_bytes == plan.total_bytes
    src = folder_root / "lmstudio-community" / "Qwen3-8B-GGUF"
    assert src.is_symlink()
    assert os.readlink(src) == str(dest / "lmstudio-community" / "Qwen3-8B-GGUF")
    dst = dest / "lmstudio-community" / "Qwen3-8B-GGUF"
    # every file copied as a real file — no symlinks inside the destination
    entries = sorted(p for p in dst.rglob("*") if p.is_file())
    assert [p.name for p in entries] == [
        "Qwen3-8B-Q4_K_M.gguf", "mmproj-F16.gguf", "model.yaml",
    ]
    assert not any(p.is_symlink() for p in dst.rglob("*"))
    assert not (dst / JOURNAL_NAME).exists()
    # the other model is untouched
    assert not (folder_root / "lmstudio-community" / "Other-GGUF").is_symlink()

    # rescan: COMPLETE + external_symlink + tier (through the link)
    scan2 = _folder_scan(folder_root)
    moved = _by_repo(scan2)["lmstudio-community/Qwen3-8B-GGUF"]
    assert moved.state.value == "complete"
    assert moved.external_symlink is True
    assert moved.size_logical == plan.total_bytes


def test_folder_move_prune_removes_source(folder_root, tmp_path):
    scan = _folder_scan(folder_root)
    model = _by_repo(scan)["lmstudio-community/Other-GGUF"]
    dest = tmp_path / "cold"
    dest.mkdir()
    plan = preflight_move(model, dest, MoveStyle.PRUNE, scan, None)
    execute_move(plan)

    assert not (folder_root / "lmstudio-community" / "Other-GGUF").exists()
    assert (dest / "lmstudio-community" / "Other-GGUF" / "other-Q8_0.gguf").read_bytes() == b"o" * 40
    # the sibling stays put
    assert (folder_root / "lmstudio-community" / "Qwen3-8B-GGUF" / "Qwen3-8B-Q4_K_M.gguf").is_file()


def test_folder_move_flat_model_goes_to_dest_root_name(tmp_path):
    root = tmp_path / "unsloth" / "models"
    flat = root / "Llama-3.2-1B-Instruct"
    flat.mkdir(parents=True)
    (flat / "model.safetensors").write_bytes(b"s" * 200)
    scan = _folder_scan(root, kind="unsloth")
    model = scan.models[0]
    assert model.repo_id == "Llama-3.2-1B-Instruct"
    dest = tmp_path / "cold"
    dest.mkdir()
    plan = preflight_move(model, dest, MoveStyle.SYMLINK, scan, None)
    assert plan.dest_model_dir == dest / "Llama-3.2-1B-Instruct"
    execute_move(plan)
    assert (dest / "Llama-3.2-1B-Instruct" / "model.safetensors").read_bytes() == b"s" * 200
    assert flat.is_symlink()


def test_folder_move_repoint_updates_symlink(folder_root, tmp_path):
    scan = _folder_scan(folder_root)
    model = _by_repo(scan)["lmstudio-community/Other-GGUF"]
    d1 = tmp_path / "d1"
    d1.mkdir()
    execute_move(preflight_move(model, d1, MoveStyle.SYMLINK, scan, None))

    scan2 = _folder_scan(folder_root)
    model2 = _by_repo(scan2)["lmstudio-community/Other-GGUF"]
    d2 = tmp_path / "d2"
    d2.mkdir()
    plan = preflight_move(model2, d2, MoveStyle.SYMLINK, scan2, None)
    assert plan.is_repoint is True
    execute_move(plan)
    src = folder_root / "lmstudio-community" / "Other-GGUF"
    assert src.is_symlink() and os.readlink(src) == str(d2 / "lmstudio-community" / "Other-GGUF")
    assert not (d1 / "lmstudio-community" / "Other-GGUF").exists()
    assert (d2 / "lmstudio-community" / "Other-GGUF" / "other-Q8_0.gguf").is_file()


def test_folder_move_journal_logs_root_kind_and_layout(folder_root, tmp_path, monkeypatch):
    scan = _folder_scan(folder_root)
    model = _by_repo(scan)["lmstudio-community/Other-GGUF"]
    dest = tmp_path / "cold"
    dest.mkdir()
    seen: list[dict] = []
    real_write = op_module.write_journal

    def spy_write(dest_dir, data):
        seen.append(dict(data))
        return real_write(dest_dir, data)

    monkeypatch.setattr(op_module, "write_journal", spy_write)
    execute_move(preflight_move(model, dest, MoveStyle.SYMLINK, scan, None))
    assert seen, "journal was never written"
    first = seen[0]
    assert first["root_kind"] == RootKind.LMSTUDIO.value
    assert first["layout"] == LayoutKind.PUBLISHER_MODEL.value
    assert first["cache_root"] == str(folder_root)


# --------------------------------------------------------------------------- #
# folder move — preflight refusals & rollback
# --------------------------------------------------------------------------- #
def test_folder_move_preflight_codes(folder_root, tmp_path, monkeypatch):
    scan = _folder_scan(folder_root)
    model = _by_repo(scan)["lmstudio-community/Other-GGUF"]
    dest = tmp_path / "cold"
    dest.mkdir()

    # read-only model flag (root/mount gate)
    ro_model = ModelEntry(
        repo_id=model.repo_id, org=model.org, name=model.name, path=model.path,
        layout=LayoutKind.PUBLISHER_MODEL, read_only=True,
    )
    with pytest.raises(MoveBlocked) as exc:
        preflight_move(ro_model, dest, MoveStyle.SYMLINK, scan, None)
    assert exc.value.code == "read_only_source"

    # read-only root flag
    ro_scan = CacheScan(cache_root=folder_root, models=[model])
    ro_root = ModelRoot(
        id=model.root_id, kind=RootKind.LMSTUDIO, path=folder_root,
        layout=LayoutKind.PUBLISHER_MODEL, read_only=True,
    )
    ro_scan.roots = [ro_root]
    model.root_id = ro_root.id
    with pytest.raises(MoveBlocked) as exc:
        preflight_move(model, dest, MoveStyle.SYMLINK, ro_scan, None)
    assert exc.value.code == "read_only_source"
    ro_root.read_only = False

    # same_path (destination is the source itself: dest_root == the folder root)
    with pytest.raises(MoveBlocked) as exc:
        preflight_move(model, folder_root, MoveStyle.SYMLINK, scan, None)
    assert exc.value.code == "same_path"

    # no_files
    empty = tmp_path / "empty-model"
    empty.mkdir()
    empty_entry = ModelEntry(
        repo_id="pub/empty", org="pub", name="empty", path=empty,
        layout=LayoutKind.PUBLISHER_MODEL, root_id=model.root_id,
    )
    with pytest.raises(MoveBlocked) as exc:
        preflight_move(empty_entry, dest, MoveStyle.SYMLINK, scan, None)
    assert exc.value.code == "no_files"

    # insufficient space (1.05x margin)
    monkeypatch.setattr(
        op_module.shutil, "disk_usage",
        lambda _p: SimpleNamespace(total=1, used=1, free=0),
    )
    with pytest.raises(MoveBlocked) as exc:
        preflight_move(model, dest, MoveStyle.SYMLINK, scan, None)
    assert exc.value.code == "insufficient_space"


def test_folder_move_failure_rolls_back_destination(folder_root, tmp_path, monkeypatch):
    scan = _folder_scan(folder_root)
    model = _by_repo(scan)["lmstudio-community/Other-GGUF"]
    dest = tmp_path / "cold"
    dest.mkdir()
    plan = preflight_move(model, dest, MoveStyle.SYMLINK, scan, None)
    calls = {"n": 0}
    real_copy = op_module._copy_file

    def flaky_copy(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] >= 1:
            raise OSError("disk on fire")
        return real_copy(*args, **kwargs)

    monkeypatch.setattr(op_module, "_copy_file", flaky_copy)
    with pytest.raises(op_module.MoveFailed) as exc:
        execute_move(plan)
    assert exc.value.rolled_back is True
    # destination cleaned up, source untouched
    assert not (dest / "lmstudio-community" / "Other-GGUF").exists()
    assert (folder_root / "lmstudio-community" / "Other-GGUF" / "other-Q8_0.gguf").is_file()
    assert not (folder_root / "lmstudio-community" / "Other-GGUF").is_symlink()


def test_folder_move_cancel_rolls_back(folder_root, tmp_path):
    scan = _folder_scan(folder_root)
    model = _by_repo(scan)["lmstudio-community/Other-GGUF"]
    dest = tmp_path / "cold"
    dest.mkdir()
    plan = preflight_move(model, dest, MoveStyle.SYMLINK, scan, None)
    token = _Token(cancel_after=0)   # cancels on the first check
    with pytest.raises(Cancelled):
        execute_move(plan, cancel=token)
    assert not (dest / "lmstudio-community" / "Other-GGUF").exists()
    assert (folder_root / "lmstudio-community" / "Other-GGUF" / "other-Q8_0.gguf").is_file()


def test_folder_move_dedupes_shared_hardlink_bytes(tmp_path):
    root = tmp_path / "gen"
    a = root / "model-a"
    b = root / "model-b"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    shared = a / "shared.bin"
    shared.write_bytes(b"z" * 64)
    os.link(shared, b / "shared.bin")
    (a / "own.bin").write_bytes(b"a" * 10)
    (b / "own.bin").write_bytes(b"b" * 10)
    scan = _folder_scan(root, kind="models_folder")
    by_repo = _by_repo(scan)
    dest = tmp_path / "cold"
    dest.mkdir()
    plan_a = preflight_move(by_repo["model-a"], dest, MoveStyle.SYMLINK, scan, None)
    assert plan_a.total_bytes == 74  # 64 + 10 (each inode once)
    assert any("hardlinked" in w for w in plan_a.warnings)
    execute_move(plan_a)
    assert (dest / "model-a" / "shared.bin").read_bytes() == b"z" * 64
    # the other model's directory entry is untouched
    assert (b / "shared.bin").read_bytes() == b"z" * 64


# --------------------------------------------------------------------------- #
# folder delete
# --------------------------------------------------------------------------- #
def test_folder_delete_dir_removes_only_model_and_measures_bytes(folder_root, tmp_path):
    scan = _folder_scan(folder_root)
    model = _by_repo(scan)["lmstudio-community/Other-GGUF"]
    model_dir = folder_root / "lmstudio-community" / "Other-GGUF"
    expected = _regular_bytes(model_dir)

    plan = plan_delete([model], cache_root=folder_root)
    assert [e.action for e in plan.entries] == ["delete_dir"]
    assert plan.bytes_freed == expected == 40
    assert plan.cache_root == folder_root
    result = execute_delete(plan, confirmed=True)
    assert result.deleted_models == ["lmstudio-community/Other-GGUF"]
    assert result.freed_bytes == expected
    assert not model_dir.exists()
    # sibling model untouched
    assert (folder_root / "lmstudio-community" / "Qwen3-8B-GGUF").is_dir()


def test_folder_delete_symlink_model_unlink_only_and_target(folder_root, tmp_path):
    scan = _folder_scan(folder_root)
    model = _by_repo(scan)["lmstudio-community/Other-GGUF"]
    dest = tmp_path / "cold"
    dest.mkdir()
    execute_move(preflight_move(model, dest, MoveStyle.SYMLINK, scan, None))
    target = dest / "lmstudio-community" / "Other-GGUF"
    assert target.is_dir()

    scan2 = _folder_scan(folder_root)
    moved = _by_repo(scan2)["lmstudio-community/Other-GGUF"]
    link = folder_root / "lmstudio-community" / "Other-GGUF"
    assert link.is_symlink()

    # default: unlink only (data kept)
    plan = plan_delete([moved], cache_root=folder_root)
    assert [(e.action, e.bytes_freed) for e in plan.entries] == [("unlink_only", 0)]
    res = execute_delete(plan, confirmed=True)
    assert res.deleted_models == ["lmstudio-community/Other-GGUF"]
    assert res.freed_bytes == 0
    assert not os.path.lexists(link)
    assert (target / "other-Q8_0.gguf").is_file()

    # second round: unlink + delete target data
    link2 = folder_root / "lmstudio-community" / "Other-GGUF"
    os.symlink(target, link2)
    scan3 = _folder_scan(folder_root)
    moved2 = _by_repo(scan3)["lmstudio-community/Other-GGUF"]
    plan2 = plan_delete([moved2], delete_targets={moved2.repo_id}, cache_root=folder_root)
    assert [e.action for e in plan2.entries] == ["unlink_and_target"]
    assert plan2.entries[0].bytes_freed == 40
    res2 = execute_delete(plan2, confirmed=True)
    assert res2.freed_bytes == 40
    assert not os.path.lexists(link2)
    assert not target.exists()


def test_folder_delete_path_guards_and_gates(folder_root, tmp_path, monkeypatch):
    scan = _folder_scan(folder_root)
    model = _by_repo(scan)["lmstudio-community/Other-GGUF"]
    model_dir = folder_root / "lmstudio-community" / "Other-GGUF"

    # hard confirm gate
    plan = plan_delete([model], cache_root=folder_root)
    with pytest.raises(DeleteNotConfirmed):
        execute_delete(plan, confirmed=False)
    assert model_dir.is_dir()

    # model dir outside the plan's cache_root → blocked up front
    outside_plan = plan_delete([model], cache_root=tmp_path / "elsewhere")
    (tmp_path / "elsewhere").mkdir()
    with pytest.raises(DeleteBlocked) as exc:
        execute_delete(outside_plan, confirmed=True)
    assert exc.value.code == "outside_cache_root"
    assert model_dir.is_dir()

    # missing cache_root → blocked
    bare = plan_delete([model], cache_root=None)
    bare.cache_root = None
    with pytest.raises(DeleteBlocked) as exc:
        execute_delete(bare, confirmed=True)
    assert exc.value.code == "missing_cache_root"

    # read-only model flag → blocked
    ro = ModelEntry(
        repo_id=model.repo_id, org=model.org, name=model.name, path=model.path,
        layout=LayoutKind.PUBLISHER_MODEL, read_only=True,
    )
    ro_plan = plan_delete([ro], cache_root=folder_root)
    with pytest.raises(DeleteBlocked) as exc:
        execute_delete(ro_plan, confirmed=True)
    assert exc.value.code == "read_only"
    assert model_dir.is_dir()

    # a real dir that is NOT a models--* dir is allowed for folder layouts
    # (and still blocked for HF-layout entries)
    hf_like = ModelEntry(
        repo_id="acme/x", org="acme", name="x", path=model_dir,
        layout=LayoutKind.HF_HUB,
    )
    hf_plan = plan_delete([hf_like], cache_root=folder_root)
    with pytest.raises(DeleteBlocked) as exc:
        execute_delete(hf_plan, confirmed=True)
    assert exc.value.code == "unsafe_path"


def test_folder_delete_shared_file_warning_and_kept_blobs_empty(tmp_path):
    root = tmp_path / "gen"
    a = root / "model-a"
    b = root / "model-b"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    shared = tmp_path / "shared_weights.bin"
    shared.write_bytes(b"S" * 100)
    (a / "own.bin").write_bytes(b"a" * 20)
    os.symlink(shared, a / "shared.bin")
    (b / "own.bin").write_bytes(b"b" * 20)
    os.symlink(shared, b / "shared.bin")
    scan = _folder_scan(root, kind="models_folder")
    model_a = _by_repo(scan)["model-a"]

    plan = plan_delete([model_a], cache_root=root)
    assert any("shared with other models" in w for w in plan.warnings)
    assert plan.kept_shared_blobs == []
    assert plan.entries[0].action == "delete_dir"
    res = execute_delete(plan, confirmed=True)
    assert res.kept_shared_blobs == []
    assert not a.exists()
    # shared target + other model untouched
    assert shared.read_bytes() == b"S" * 100
    assert (b / "shared.bin").is_symlink()
    assert (b / "own.bin").read_bytes() == b"b" * 20


def test_folder_delete_orphan_blob_logic_not_applied_to_folder_root(folder_root):
    scan = _folder_scan(folder_root)
    models = list(scan.models)
    plan = plan_delete(models, cache_root=folder_root)
    assert plan.orphan_blobs == []
    assert plan.refs_to_rewrite == []
    assert plan.locks_to_remove == []
    assert plan.kept_shared_blobs == []


# --------------------------------------------------------------------------- #
# DeleteBatchResult
# --------------------------------------------------------------------------- #
def test_delete_batch_result_aggregates():
    from hf_analyst.operations import DeleteResult

    r1 = DeleteResult(deleted_models=["a/one"], freed_bytes=100)
    r2 = DeleteResult(deleted_models=["b/two", "b/three"], freed_bytes=50, warnings=["w"])
    batch = DeleteBatchResult()
    for r in (r1, r2):
        batch.results.append(r)
        batch.deleted_models.extend(r.deleted_models)
        batch.freed_bytes += r.freed_bytes
        batch.warnings.extend(r.warnings)
    assert batch.deleted_models == ["a/one", "b/two", "b/three"]
    assert batch.freed_bytes == 150
    assert batch.warnings == ["w"]
    assert len(batch.results) == 2
    assert batch.errors == []
    assert batch.removed_blobs == [] and batch.kept_shared_blobs == []
