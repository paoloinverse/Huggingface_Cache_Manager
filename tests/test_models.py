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
    LayoutKind,
    LinkStatus,
    ModelEntry,
    ModelRoot,
    MountInfo,
    MoveStyle,
    RootKind,
    StorageTier,
    SymlinkChain,
    SymlinkHop,
    group_models_by_root,
    models_in_root,
    root_for_model,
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


# --------------------------------------------------------------------------- #
# SP-11 — multi-root data model
# --------------------------------------------------------------------------- #
def test_root_kind_and_layout_enums_are_str_values():
    assert [k.value for k in RootKind] == [
        "hf_cache", "hf_cache_external", "unsloth", "lmstudio", "models_folder",
    ]
    assert [l.value for l in LayoutKind] == [
        "hf_hub", "publisher_model", "flat", "unknown",
    ]
    for enum_cls in (RootKind, LayoutKind):
        for member in enum_cls:
            assert isinstance(member, str)
    assert json.dumps({"kind": RootKind.UNSLOTH, "layout": LayoutKind.FLAT}) == (
        '{"kind": "unsloth", "layout": "flat"}'
    )


def test_model_root_defaults_display_names_and_hf_layout():
    r = ModelRoot(id="hf_cache:abc", kind=RootKind.HF_CACHE, path=Path("/hub"))
    assert r.label == "" and r.source == ""
    assert r.enabled is True and r.user_defined is False and r.exists is False
    assert r.real_path is None and r.layout is LayoutKind.UNKNOWN
    assert r.read_only is False and r.mount is None
    assert (r.model_count, r.total_unique_bytes, r.total_logical_bytes) == (0, 0, 0)
    assert r.warnings == [] and r.problems == []
    assert r.display_name == "Hugging Face cache"
    assert r.is_hf_layout is False
    r.layout = LayoutKind.HF_HUB
    assert r.is_hf_layout is True

    expected = {
        RootKind.HF_CACHE: "Hugging Face cache",
        RootKind.HF_CACHE_EXTERNAL: "External HF cache",
        RootKind.UNSLOTH: "Unsloth Studio models",
        RootKind.LMSTUDIO: "LM Studio models",
        RootKind.MODELS_FOLDER: "Models folder",
    }
    for kind, name in expected.items():
        assert ModelRoot(id="x", kind=kind).display_name == name
    assert ModelRoot(id="x", kind=RootKind.LMSTUDIO, label="My LM Studio").display_name == "My LM Studio"


def test_model_root_json_round_trip_full():
    root = ModelRoot(
        id="lmstudio:0123456789",
        kind=RootKind.LMSTUDIO,
        path=Path("/home/u/.lmstudio/models"),
        label="LM Studio models",
        source="lmstudio:settings",
        enabled=False,
        user_defined=True,
        exists=True,
        real_path=Path("/data/lm/models"),
        layout=LayoutKind.PUBLISHER_MODEL,
        read_only=True,
        mount=MountInfo(device="/dev/sdb1", mountpoint=Path("/data"), fstype="ext4",
                        options=("ro",), read_only=True),
        model_count=3,
        total_unique_bytes=1234,
        total_logical_bytes=2345,
        warnings=["nested inside X"],
        problems=["path is not readable"],
    )
    restored = ModelRoot.from_dict(root.to_dict())
    assert restored == root
    assert restored.kind is RootKind.LMSTUDIO
    assert restored.layout is LayoutKind.PUBLISHER_MODEL
    assert isinstance(restored.path, Path) and isinstance(restored.real_path, Path)
    assert isinstance(restored.mount, MountInfo)


def test_model_root_from_dict_tolerates_missing_unknown_and_bad_enum():
    r = ModelRoot.from_dict({
        "id": "x:1",
        "path": "/p",
        "kind": "not-a-kind",
        "layout": "not-a-layout",
        "future_field": 123,
    })
    assert r.kind is RootKind.HF_CACHE
    assert r.layout is LayoutKind.UNKNOWN
    assert r.id == "x:1" and r.path == Path("/p")
    assert r.enabled is True
    assert len(r.warnings) == 2  # bad kind + bad layout recorded
    minimal = ModelRoot.from_dict({})
    assert minimal.kind is RootKind.HF_CACHE and minimal.path is None


def test_model_entry_new_fields_default_and_round_trip():
    m = ModelEntry(org="o", name="m")
    assert m.root_id == ""
    assert m.root_kind is RootKind.HF_CACHE
    assert m.layout is LayoutKind.HF_HUB

    tagged = ModelEntry(
        repo_id="pub/model",
        root_id="models_folder:abcdef0123",
        root_kind=RootKind.MODELS_FOLDER,
        layout=LayoutKind.PUBLISHER_MODEL,
    )
    d = tagged.to_dict()
    assert d["root_kind"] == "models_folder"
    assert d["layout"] == "publisher_model"
    assert ModelEntry.from_dict(d) == tagged


def test_model_entry_old_json_without_new_keys_gets_hf_defaults():
    old = {"repo_id": "unsloth/m", "state": "complete", "size_logical": 10}
    m = ModelEntry.from_dict(old)
    assert m.root_id == ""
    assert m.root_kind is RootKind.HF_CACHE
    assert m.layout is LayoutKind.HF_HUB
    # invalid enum strings fall back instead of raising
    bad = ModelEntry.from_dict({"repo_id": "a/b", "root_kind": "junk", "layout": "junk"})
    assert bad.root_kind is RootKind.HF_CACHE and bad.layout is LayoutKind.HF_HUB


def test_blob_ref_root_id_default_round_trip_and_old_json():
    b = BlobRef(path=Path("/hub/blobs/aa/bb"))
    assert b.root_id == ""
    assert b.to_dict()["root_id"] == ""
    tagged = BlobRef(path=Path("/hub/blobs/aa/bb"), root_id="hf_cache:0123456789")
    assert BlobRef.from_dict(tagged.to_dict()) == tagged
    old = {"path": "/hub/blobs/aa/bb", "size": 5}
    assert BlobRef.from_dict(old).root_id == ""


def test_cache_scan_roots_round_trip_and_old_json():
    root = ModelRoot(
        id="hf_cache:0123456789", kind=RootKind.HF_CACHE, path=Path("/hub"),
        exists=True, real_path=Path("/hub"), layout=LayoutKind.HF_HUB,
        model_count=1, total_unique_bytes=10, total_logical_bytes=10,
    )
    model = ModelEntry(
        repo_id="unsloth/m", root_id=root.id, root_kind=RootKind.HF_CACHE,
        layout=LayoutKind.HF_HUB, size_logical=10,
    )
    scan = CacheScan(
        cache_root=Path("/hub"), roots=[root], models=[model],
        hub_blobs=[BlobRef(path=Path("/hub/blobs/aa/x"), size=10, root_id=root.id)],
    )
    restored = CacheScan.from_json(scan.to_json())
    assert restored == scan
    assert restored.roots[0].id == root.id
    assert restored.models[0].root_id == root.id
    assert restored.hub_blobs[0].root_id == root.id
    assert isinstance(restored.roots[0], ModelRoot)

    # old JSON without roots/new keys loads with HF defaults
    old_json = json.dumps({
        "cache_root": "/hub",
        "models": [{"repo_id": "unsloth/m", "state": "complete"}],
        "hub_blobs": [{"path": "/hub/blobs/aa/x"}],
    })
    legacy = CacheScan.from_json(old_json)
    assert legacy.roots == []
    assert legacy.models[0].root_kind is RootKind.HF_CACHE
    assert legacy.models[0].layout is LayoutKind.HF_HUB
    assert legacy.hub_blobs[0].root_id == ""


def test_root_for_model_by_id_fallback_path_and_legacy():
    primary = ModelRoot(id="hf_cache:aaa", kind=RootKind.HF_CACHE,
                        path=Path("/hub"), real_path=Path("/hub"))
    nested = ModelRoot(id="models_folder:bbb", kind=RootKind.MODELS_FOLDER,
                       path=Path("/hub/sub"), real_path=Path("/hub/sub"))
    scan = CacheScan(cache_root=Path("/hub"), roots=[primary, nested])

    by_id = ModelEntry(repo_id="o/m", root_id="models_folder:bbb", path=Path("/elsewhere"))
    assert root_for_model(scan, by_id) is nested

    # empty/unknown root_id falls back to longest containing real_path
    by_path = ModelEntry(repo_id="o/m", path=Path("/hub/sub/models--o--m"),
                         real_path=Path("/hub/sub/models--o--m"))
    assert root_for_model(scan, by_path) is nested
    in_primary = ModelEntry(repo_id="o/n", path=Path("/hub/models--o--n"),
                            real_path=Path("/hub/models--o--n"))
    assert root_for_model(scan, in_primary) is primary
    unknown = ModelEntry(repo_id="o/x", path=Path("/other/models--o--x"),
                         real_path=Path("/other/models--o--x"))
    assert root_for_model(scan, unknown) is None

    # legacy scan without roots → None even with root_id set
    legacy_scan = CacheScan(cache_root=Path("/hub"))
    assert root_for_model(legacy_scan, by_id) is None


def test_models_in_root_and_group_models_by_root():
    r1 = ModelRoot(id="r1", kind=RootKind.HF_CACHE, path=Path("/a"))
    r2 = ModelRoot(id="r2", kind=RootKind.LMSTUDIO, path=Path("/b"))
    scan = CacheScan(
        cache_root=Path("/a"),
        roots=[r1, r2],
        models=[
            ModelEntry(repo_id="o/one", root_id="r1"),
            ModelEntry(repo_id="o/ghost", root_id="unknown-root"),
            ModelEntry(repo_id="o/untagged"),
            ModelEntry(repo_id="o/two", root_id="r2"),
        ],
    )
    assert [m.repo_id for m in models_in_root(scan, "r1")] == ["o/one"]
    assert models_in_root(scan, "r2")[0].repo_id == "o/two"
    assert models_in_root(scan, "nope") == []

    groups = group_models_by_root(scan)
    assert list(groups) == ["r1", "r2", ""]  # roots order, unknown last under ""
    assert [m.repo_id for m in groups["r1"]] == ["o/one"]
    assert [m.repo_id for m in groups["r2"]] == ["o/two"]
    assert [m.repo_id for m in groups[""] ] == ["o/ghost", "o/untagged"]

    # every discovered root gets a key even without models; legacy scan → one "" group
    empty = CacheScan(cache_root=Path("/a"), roots=[r1, r2], models=[])
    assert list(group_models_by_root(empty)) == ["r1", "r2"]
    legacy = CacheScan(models=[ModelEntry(repo_id="o/m")])
    assert list(group_models_by_root(legacy)) == [""]
