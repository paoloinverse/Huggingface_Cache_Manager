"""Unit tests for hf_analyst.models (SP-01). Pure dataclasses — no FS access."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from hf_analyst.models import (
    BlobRef,
    CacheScan,
    CacheState,
    FileEntry,
    LinkStatus,
    ModelEntry,
    MountInfo,
    MoveStyle,
    StorageTier,
    SymlinkChain,
    SymlinkHop,
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def chain(hops: list[SymlinkHop], status: LinkStatus, **kw) -> SymlinkChain:
    return SymlinkChain(
        start=Path("/cache/models--o--m/snapshots/abc/" + kw.pop("rel")),
        hops=hops,
        status=status,
        **kw,
    )


def hop(path: str, raw: str = "../../blobs/deadbeef") -> SymlinkHop:
    return SymlinkHop(path=Path(path), raw_target=raw, resolved=Path("/cache/blobs/x"), exists=True)


# --------------------------------------------------------------------------- #
# enums
# --------------------------------------------------------------------------- #
def test_enum_values_serialize_to_plain_json_strings():
    payload = json.dumps(
        {
            "state": CacheState.COMPLETE,
            "link": LinkStatus.CASCADED,
            "tier": StorageTier.COLD,
            "style": MoveStyle.PRUNE,
        }
    )
    assert json.loads(payload) == {
        "state": "complete",
        "link": "cascaded",
        "tier": "cold",
        "style": "prune",
    }
    # round-trip back through the enums
    data = json.loads(payload)
    assert CacheState(data["state"]) is CacheState.COMPLETE
    assert LinkStatus(data["link"]) is LinkStatus.CASCADED
    assert StorageTier(data["tier"]) is StorageTier.COLD
    assert MoveStyle(data["style"]) is MoveStyle.PRUNE


def test_all_enum_members_are_str():
    for enum_cls in (CacheState, LinkStatus, StorageTier, MoveStyle):
        for member in enum_cls:
            assert isinstance(member, str)
            assert member.value == member.value.lower()


# --------------------------------------------------------------------------- #
# ModelEntry name parsing
# --------------------------------------------------------------------------- #
def test_from_dirname_splits_on_first_double_dash_only():
    org, name = ModelEntry.from_dirname("models--unsloth--Qwen4-35B-A3B-GGUF")
    assert (org, name) == ("unsloth", "Qwen4-35B-A3B-GGUF")

    # "--" inside the model name is allowed: only the FIRST separator splits.
    org, name = ModelEntry.from_dirname("models--meta-llama--Llama-3--8B-Instruct")
    assert (org, name) == ("meta-llama", "Llama-3--8B-Instruct")

    # works without the models-- prefix too
    org, name = ModelEntry.from_dirname("unsloth--medgemma")
    assert (org, name) == ("unsloth", "medgemma")


@pytest.mark.parametrize("bad", ["", "models--onlyorg", "plain-name", "models----x"])
def test_from_dirname_rejects_garbage(bad):
    with pytest.raises(ValueError):
        ModelEntry.from_dirname(bad)


def test_dirname_and_repo_id_consistency():
    m = ModelEntry(org="unsloth", name="bge-small-en-v1.5")
    assert m.dirname == "models--unsloth--bge-small-en-v1.5"
    assert m.repo_id == "unsloth/bge-small-en-v1.5"

    m2 = ModelEntry(repo_id="Qwen/Qwen4-35B-A3B-Unbound-GGUF")
    assert (m2.org, m2.name) == ("Qwen", "Qwen4-35B-A3B-Unbound-GGUF")
    assert m2.dirname == "models--Qwen--Qwen4-35B-A3B-Unbound-GGUF"


# --------------------------------------------------------------------------- #
# SymlinkChain labels & hop counts
# --------------------------------------------------------------------------- #
def test_hop_count_is_number_of_links_not_path_depth():
    c = chain([], LinkStatus.REAL, rel="config.json")
    assert (c.hop_count, c.label) == (0, "Real file")

    c = chain([hop("/cache/models--o--m/snapshots/a/f.gguf", "../../blobs/aa")], LinkStatus.SYMLINK, rel="f.gguf")
    assert (c.hop_count, c.label) == (1, "1-hop")

    # classic shared-blob layout: snapshot -> model blob (symlink) -> hub blob
    hops = [hop("/cache/models--o--m/snapshots/a/f.gguf"), hop("/cache/models--o--m/blobs/aa", "../../blobs/de/537fac")]
    c = chain(hops, LinkStatus.CASCADED, rel="f.gguf")
    assert (c.hop_count, c.label) == (2, "Cascaded (2-hop)")

    hops.append(hop("/cache/blobs/de/537fac"))
    c = chain(hops, LinkStatus.CASCADED, rel="f.gguf")
    assert (c.hop_count, c.label) == (3, "Cascaded (3-hop)")


def test_broken_loop_denied_labels():
    broken = chain([hop("/cache/models--o--m/snapshots/a/f.gguf")], LinkStatus.BROKEN,
                   final_exists=False, rel="f.gguf")
    assert broken.label == "Broken"

    loop = SymlinkChain(start=Path("x"), status=LinkStatus.LOOP)  # no hops needed
    assert loop.label == "Loop" and loop.hop_count == 0

    denied = SymlinkChain(start=Path("x"), status=LinkStatus.DENIED, error="PermissionError")
    assert denied.label == "Denied"


def test_symlink_chain_equality_and_slots():
    a = chain([hop("/p")], LinkStatus.SYMLINK, rel="f")
    b = chain([hop("/p")], LinkStatus.SYMLINK, rel="f")
    assert a == b and a.to_dict() == b.to_dict()
    plain = SymlinkChain(start=a.start)  # real file at the same start path
    assert a != plain


# --------------------------------------------------------------------------- #
# frozen-ness contract
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("cls,kwargs", [
    (MountInfo, {"device": "/dev/nvme0n1p1"}),
    (SymlinkHop, {"path": Path("/x")}),
    (BlobRef, {"path": Path("/b/xx/sha")}),
    (FileEntry, {"rel_path": "f.gguf"}),
])
def test_value_objects_are_frozen(cls, kwargs):
    obj = cls(**kwargs)
    with pytest.raises(Exception):  # FrozenInstanceError (subclass of AttributeError)
        setattr(obj, next(iter(kwargs)), "boom")


# --------------------------------------------------------------------------- #
# sizes
# --------------------------------------------------------------------------- #
def test_size_exclusive_is_derived():
    m = ModelEntry(org="o", name="m", size_logical=1_000, size_shared=300)
    assert m.size_exclusive == 700


# --------------------------------------------------------------------------- #
# CacheScan JSON round-trip (req. 6: CLI dump in SP-05/SP-10)
# --------------------------------------------------------------------------- #
def build_populated_scan() -> CacheScan:
    c2 = chain(
        [hop("/hub/cache/models--unsloth--m/snapshots/c/f.gguf"), hop("/hub/cache/models--unsloth--m/blobs/aa")],
        LinkStatus.CASCADED, final_exists=True, rel="f.gguf",
    )
    c2.cross_device = True
    model = ModelEntry(
        repo_id="unsloth/m",
        path=Path("/hub/cache/models--unsloth--m"),
        real_path=Path("/cold/unsloth/m"),
        state=CacheState.COMPLETE,
        size_logical=4_000_000_000,
        size_shared=1_234,
        quantizations=["Q4_K_M", "Q8_0"],
        primary_quant="Q4_K_M",
        snapshots=["c0ffee1234567890"],
        refs={"main": "c0ffee1234567890"},
        files=[FileEntry(rel_path="f.gguf", snapshot_path=Path("/hub/cache/models--unsloth--m/snapshots/c/f.gguf"),
                         chain=c2, size=4_000_000_000, quant="Q4_K_M", is_weight=True)],
        chains={"f.gguf": c2},
        storage_tier=StorageTier.COLD,
        mount=MountInfo(device="/dev/sdb1", mountpoint=Path("/cold"), fstype="ext4",
                        options=("rw", "relatime"), read_only=False),
        external_symlink=True,
        shared_blobs=["de537fac73"],
        problems=["transient: recheck later"],
    )
    blob = BlobRef(path=Path("/hub/blobs/de/537fac"), size=4_000_000_000,
                   referrers=("models--unsloth--m/blobs/aa", "models--x--n/blobs/aa"),
                   refcount=2, shared=True, is_hub_blob=True)
    return CacheScan(
        cache_root=Path("/hub/cache"),
        real_root=Path("/data/hub-cache"),
        mount=MountInfo(device="/dev/nvme0n1p1", mountpoint=Path("/data"), fstype="ext4", read_only=False),
        models=[model],
        hub_blobs=[blob],
        total_unique_bytes=8_000_001_234,
        total_logical_bytes=8_000_002_468,
        scanned_at=datetime(2026, 12, 16, 21, 35, 3, 123456, tzinfo=timezone.utc),
        duration_s=1.234,
        warnings=["skipped unreadable dir"],
        read_only=False,
        source="default",
    )


def test_cache_scan_json_round_trip():
    scan = build_populated_scan()
    restored = CacheScan.from_json(scan.to_json())
    assert restored == scan
    # Paths really came back as Path, datetime as aware datetime
    assert isinstance(restored.cache_root, Path)
    assert restored.scanned_at.tzinfo is not None
    assert isinstance(restored.models[0].chains["f.gguf"], SymlinkChain)
    assert restored.models[0].files[0].chain.cross_device is True


def test_cache_scan_empty_round_trip_and_json_is_text():
    scan = CacheScan(cache_root=Path("/hub"), source="env:HF_HUB_CACHE")
    text = scan.to_json()
    assert isinstance(text, str)
    assert json.loads(text)["source"] == "env:HF_HUB_CACHE"
    assert CacheScan.from_json(text) == scan


def test_model_entry_to_dict_from_dict_round_trip():
    m = build_populated_scan().models[0]
    m2 = ModelEntry.from_dict(m.to_dict())
    assert m2 == m
    assert m2.repo_id == "unsloth/m"
