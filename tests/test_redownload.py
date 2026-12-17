"""SP-09 acceptance tests — redownload through huggingface_hub (download mocked, no network).

Covers the subplan test plan: ``validate_repo_id`` rejection, the kwargs passed
to ``snapshot_download`` checked against the installed 1.33 signature (never
``resume_download``), the success path with a mocked download that writes a
real model into a tmp cache (then ``scan_cache`` shows it COMPLETE), the error
path (``ConnectionError`` → ``RedownloadResult.error``), cancel-before-start,
the progress tqdm hook and the sequential ``redownload_many`` batch.
"""
from __future__ import annotations

import inspect
from pathlib import Path

import pytest

import hf_analyst.operations as op
from hf_analyst.models import CacheState
from hf_analyst.scanner import scan_cache
from hf_analyst.workers import CancelToken, ProgressReporter
from tests.conftest import build_model

REPO = "acme/half-downloaded"
FILES = {
    "config.json": b'{"torch_dtype": "float16"}',
    "model.safetensors": b"complete-weights" * 8,
}


def write_model(cache_dir: Path, repo_id: str, files: dict[str, bytes] | None = None) -> Path:
    """Mock download body: build a real, COMPLETE model dir in ``cache_dir``."""
    org, name = repo_id.split("/", 1)
    built = build_model(Path(cache_dir), org, name, dict(files or FILES))
    return built.path


# --------------------------------------------------------------------------- #
# repo id validation
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("bad", ["bad/id/with/slashes", "foo--bar", "other..repo", "", "a" * 120])
def test_invalid_repo_id_raises_value_error(bad, tmp_path):
    called: list = []
    with pytest.raises(ValueError):
        op.redownload(bad, tmp_path, progress=None)
    assert called == []


def test_invalid_repo_id_never_calls_download(monkeypatch, tmp_path):
    def boom(**kwargs):  # pragma: no cover - must not be reached
        raise AssertionError("snapshot_download must not be called for an invalid id")

    monkeypatch.setattr(op, "snapshot_download", boom)
    with pytest.raises(ValueError):
        op.redownload("not a repo id", tmp_path)


# --------------------------------------------------------------------------- #
# kwargs policy (installed huggingface_hub 1.33 signature)
# --------------------------------------------------------------------------- #
def test_chosen_kwargs_exist_in_installed_signature():
    import huggingface_hub

    params = inspect.signature(huggingface_hub.snapshot_download).parameters
    assert "resume_download" not in params          # removed in 1.x — never passed
    for name in op.SNAPSHOT_DOWNLOAD_KWARGS:
        assert name in params, name
    assert "tqdm_class" in params


def test_redownload_passes_exactly_the_expected_kwargs(monkeypatch, tmp_path):
    calls: list[dict] = []

    def fake(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        calls.append({"repo_id": repo_id, "cache_dir": cache_dir,
                      "revision": revision, "tqdm_class": tqdm_class})
        write_model(Path(cache_dir), repo_id)
        return str(Path(cache_dir) / "snapshots")

    monkeypatch.setattr(op, "snapshot_download", fake)
    res = op.redownload(REPO, tmp_path)

    assert res.error is None
    assert len(calls) == 1
    call = calls[0]
    assert call["repo_id"] == REPO
    assert call["cache_dir"] == str(tmp_path.absolute())
    assert call["revision"] == "main"
    assert call["tqdm_class"] is None               # no progress reporter → not passed
    assert set(call) == {"repo_id", "cache_dir", "revision", "tqdm_class"}
    # every key we actually sent exists in the installed signature
    import huggingface_hub
    params = inspect.signature(huggingface_hub.snapshot_download).parameters
    assert {"repo_id", "cache_dir", "revision"} <= set(params)


def test_revision_is_forwarded(monkeypatch, tmp_path):
    seen: list[dict] = []

    def fake(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        seen.append({"repo_id": repo_id, "cache_dir": cache_dir, "revision": revision})
        write_model(Path(cache_dir), repo_id)

    monkeypatch.setattr(op, "snapshot_download", fake)
    op.redownload(REPO, tmp_path, revision="abc123")
    assert seen[0]["revision"] == "abc123"


def test_unsupported_kwargs_are_filtered_out(monkeypatch, tmp_path):
    """A version whose signature lacks ``tqdm_class`` must still work with progress."""
    seen: list[dict] = []

    def old_style(repo_id, *, cache_dir=None, revision=None):   # no tqdm_class
        seen.append({"repo_id": repo_id, "cache_dir": cache_dir, "revision": revision})
        write_model(Path(cache_dir), repo_id)

    monkeypatch.setattr(op, "snapshot_download", old_style)
    calls: list = []
    res = op.redownload(REPO, tmp_path, progress=lambda *a: calls.append(a))
    assert res.error is None
    assert seen and "tqdm_class" not in seen[0]
    assert calls                                     # the terminal 100 % message still fires


# --------------------------------------------------------------------------- #
# success path end-to-end: mocked download → scan_cache sees a COMPLETE model
# --------------------------------------------------------------------------- #
def test_success_path_then_scan_shows_complete_model(monkeypatch, tmp_path):
    cache = tmp_path / "hub"

    def fake(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        write_model(Path(cache_dir), repo_id)
        return str(Path(cache_dir) / "models--acme--half-downloaded" / "snapshots")

    monkeypatch.setattr(op, "snapshot_download", fake)
    res = op.redownload(REPO, cache)

    assert res.repo_id == REPO
    assert res.error is None
    assert res.resumed is False
    assert res.downloaded_bytes > 0
    assert res.duration_s >= 0.0

    scan = scan_cache(cache)
    assert [m.repo_id for m in scan.models] == [REPO]
    model = scan.models[0]
    assert model.state is CacheState.COMPLETE
    assert model.size_logical == sum(len(v) for v in FILES.values())


def test_resumed_flag_set_when_incomplete_blobs_exist(monkeypatch, tmp_path, partial_cache):
    cache = partial_cache.root
    assert list((cache / "models--acme--half-downloaded" / "blobs").glob("*.incomplete"))

    def fake(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        # complete the partial download: drop the .incomplete blob and its lock
        model_dir = Path(cache_dir) / "models--acme--half-downloaded"
        for inc in model_dir.glob("blobs/*.incomplete"):
            inc.unlink()
        locks = Path(cache_dir) / ".locks" / "models--acme--half-downloaded"
        for lock in locks.glob("*.lock"):
            lock.unlink()
        return str(model_dir / "snapshots")

    monkeypatch.setattr(op, "snapshot_download", fake)
    res = op.redownload(REPO, cache)

    assert res.error is None
    assert res.resumed is True


def test_fresh_download_is_not_resumed(monkeypatch, tmp_path):
    def fake(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        write_model(Path(cache_dir), repo_id)

    monkeypatch.setattr(op, "snapshot_download", fake)
    res = op.redownload(REPO, tmp_path / "fresh")
    assert res.resumed is False
    assert res.error is None


# --------------------------------------------------------------------------- #
# error path — never raises out of the worker
# --------------------------------------------------------------------------- #
def test_connection_error_is_captured_in_result(monkeypatch, tmp_path):
    def fake(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        raise ConnectionError("network unreachable")

    monkeypatch.setattr(op, "snapshot_download", fake)
    res = op.redownload(REPO, tmp_path)

    assert res.repo_id == REPO
    assert res.error is not None
    assert "ConnectionError" in res.error and "network unreachable" in res.error
    assert res.downloaded_bytes == 0
    assert res.duration_s >= 0.0


def test_generic_os_error_is_captured(monkeypatch, tmp_path):
    def fake(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        raise OSError("disk full")

    monkeypatch.setattr(op, "snapshot_download", fake)
    res = op.redownload(REPO, tmp_path)
    assert res.error and "OSError" in res.error and "disk full" in res.error


# --------------------------------------------------------------------------- #
# cancel semantics (before start; between models in the batch)
# --------------------------------------------------------------------------- #
def test_cancel_before_start_raises_cancelled_and_never_downloads(monkeypatch, tmp_path):
    called: list = []

    def fake(*args, **kwargs):  # pragma: no cover - must not run
        called.append(1)
        raise AssertionError("must not download when already cancelled")

    monkeypatch.setattr(op, "snapshot_download", fake)
    token = CancelToken()
    token.cancel()
    with pytest.raises(Exception) as ei:
        op.redownload(REPO, tmp_path, cancel=token)
    assert type(ei.value).__name__ == "Cancelled"
    assert called == []


def test_redownload_many_cancels_between_models(monkeypatch, tmp_path):
    token = CancelToken()
    started: list[str] = []

    def fake(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        started.append(repo_id)
        write_model(Path(cache_dir), repo_id)
        token.cancel()                               # user hits Cancel mid-batch

    monkeypatch.setattr(op, "snapshot_download", fake)
    with pytest.raises(Exception) as ei:
        op.redownload_many(["acme/one", "acme/two"], tmp_path, cancel=token)
    assert type(ei.value).__name__ == "Cancelled"
    assert started == ["acme/one"]


# --------------------------------------------------------------------------- #
# progress hook (tqdm_class)
# --------------------------------------------------------------------------- #
def test_progress_tqdm_class_forwards_bytes(monkeypatch, tmp_path):
    progress_calls: list[tuple] = []

    def fake(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        assert tqdm_class is not None
        with tqdm_class(desc="Downloading bytes", total=0, unit="B", unit_scale=True,
                        initial=0) as bar:
            bar.update(100)
            bar.update(50)
            bar.refresh()
            bar.set_description("x")
            bar.set_description_str("y")
            bar.set_postfix_str("10B/s", refresh=False)
            assert isinstance(bar.format_dict, dict)
            assert bar.n == 150 and bar.total == 0
        bar.close()
        write_model(Path(cache_dir), repo_id)

    monkeypatch.setattr(op, "snapshot_download", fake)
    res = op.redownload(REPO, tmp_path, progress=lambda d, t, m: progress_calls.append((d, t, m)))

    assert res.error is None
    assert (100, 0, f"downloading {REPO}") in progress_calls
    assert (150, 0, f"downloading {REPO}") in progress_calls
    assert progress_calls[-1][0] == progress_calls[-1][1] == 1   # terminal 100 %


def test_progress_works_with_the_real_progress_reporter(monkeypatch, tmp_path):
    emitted: list[tuple] = []

    def fake(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        with tqdm_class(desc="Reconstructing", total=200, unit="B") as bar:
            bar.update(50)
            bar.update(50)
        write_model(Path(cache_dir), repo_id)

    monkeypatch.setattr(op, "snapshot_download", fake)
    reporter = ProgressReporter(lambda pct, msg: emitted.append((pct, msg)), label="dl")
    res = op.redownload(REPO, tmp_path, progress=reporter)
    reporter.finish()
    assert res.error is None
    percents = [p for p, _ in emitted]
    assert 25 in percents                             # first emit always passes
    assert percents == sorted(percents)             # monotonic non-decreasing (throttled)
    assert emitted[-1][0] == 100                    # terminal emit


def test_progress_tqdm_class_survives_hf_style_attributes(monkeypatch, tmp_path):
    """The 1.33 bars touch format_dict/n/total/set_postfix_str — all present."""
    def fake(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        bar = tqdm_class(desc="Reconstructing (incomplete total...)", total=None)
        assert bar.total == 0
        bar.total = 500
        bar.update_transfer(10)
        bar.update(20)
        bar.set_postfix_str("x", refresh=False)
        bar.close()
        write_model(Path(cache_dir), repo_id)

    monkeypatch.setattr(op, "snapshot_download", fake)
    res = op.redownload(REPO, tmp_path, progress=lambda *a: None)
    assert res.error is None


# --------------------------------------------------------------------------- #
# redownload_many aggregation
# --------------------------------------------------------------------------- #
def test_redownload_many_aggregates_and_collects_errors(monkeypatch, tmp_path):
    def fake(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        if repo_id == "acme/broken":
            raise ConnectionError("offline")
        write_model(Path(cache_dir), repo_id)

    monkeypatch.setattr(op, "snapshot_download", fake)
    batch = op.redownload_many(["acme/one", "acme/broken", "acme/two"], tmp_path)

    assert batch.models_downloaded == 2
    assert len(batch.errors) == 1 and "acme/broken" in batch.errors[0]
    assert "ConnectionError" in batch.errors[0]
    assert batch.downloaded_bytes == sum(r.downloaded_bytes for r in batch.results)
    assert [r.repo_id for r in batch.results] == ["acme/one", "acme/broken", "acme/two"]
    assert batch.results[1].error is not None
    assert batch.duration_s >= 0.0
    assert {m.repo_id for m in scan_cache(tmp_path).models} == {"acme/one", "acme/two"}


def test_redownload_many_records_invalid_repo_id_as_error(monkeypatch, tmp_path):
    def fake(repo_id, *, cache_dir=None, revision=None, tqdm_class=None):
        write_model(Path(cache_dir), repo_id)

    monkeypatch.setattr(op, "snapshot_download", fake)
    batch = op.redownload_many(["acme/ok", "bad--id"], tmp_path)
    assert batch.models_downloaded == 1
    assert len(batch.errors) == 1 and "bad--id" in batch.errors[0]
    assert "ValueError" in batch.errors[0]


# --------------------------------------------------------------------------- #
# result record shape (contract field order)
# --------------------------------------------------------------------------- #
def test_redownload_result_field_order():
    import dataclasses

    names = [f.name for f in dataclasses.fields(op.RedownloadResult)]
    assert names == ["repo_id", "downloaded_bytes", "resumed", "duration_s", "error"]
    dnames = [f.name for f in dataclasses.fields(op.DeleteResult)]
    assert dnames == ["deleted_models", "freed_bytes", "removed_blobs",
                      "kept_shared_blobs", "warnings", "errors"]
    enames = [f.name for f in dataclasses.fields(op.DeleteEntry)]
    assert enames == ["model", "action", "target", "bytes_freed"]
