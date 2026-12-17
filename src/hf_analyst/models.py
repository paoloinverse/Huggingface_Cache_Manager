"""Shared data model for HF Cache Analyst (SP-01).

This module is the *vocabulary contract* every other module consumes:
enums, frozen value objects and mutable progress-filled records describing a
Hugging Face cache.  Pure stdlib — it must never import Qt or huggingface_hub
so that scanners, operations and the CLI run headless.

Conventions (subplans/00-index.md "Shared contracts"):
- Enums subclass ``(str, Enum)`` so they serialize to plain JSON strings.
- ``MountInfo``, ``SymlinkHop``, ``BlobRef`` and ``FileEntry`` are frozen;
  ``ModelEntry``, ``SymlinkChain`` and ``CacheScan`` are mutable because the
  scanner fills them progressively.
- Sizes: ``size_logical`` counts each distinct real blob reachable through a
  model's snapshots exactly once; ``size_shared`` is the part of it whose blob
  is referenced by another model; ``size_exclusive = size_logical - size_shared``.

Do not rename existing fields without appending an ADL entry to tracking.md.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields as _dataclass_fields
from datetime import datetime
from enum import Enum
from pathlib import Path

__all__ = [
    "Cancelled",
    "CacheState",
    "LinkStatus",
    "StorageTier",
    "MoveStyle",
    "RootKind",
    "LayoutKind",
    "MountInfo",
    "SymlinkHop",
    "SymlinkChain",
    "BlobRef",
    "FileEntry",
    "ModelRoot",
    "ModelEntry",
    "CacheScan",
    "root_for_model",
    "models_in_root",
    "group_models_by_root",
]


# --------------------------------------------------------------------------- #
# cancellation primitive (ADL-32, SP-08)
# --------------------------------------------------------------------------- #
class Cancelled(Exception):
    """Raised by operations that were cancelled; the ONLY exception mapping to
    a worker ``cancelled()`` instead of ``failed()``.

    Lives here (not in :mod:`hf_analyst.workers`) so headless modules — above
    all ``operations.py`` — can raise the exact class ``OperationWorker.run``
    catches without importing Qt.  ``workers`` re-exports it, so every existing
    ``from hf_analyst.workers import Cancelled`` keeps working with identical
    class identity.
    """


# --------------------------------------------------------------------------- #
# Enums
# --------------------------------------------------------------------------- #
class CacheState(str, Enum):
    """Health of a cached model repository."""

    COMPLETE = "complete"     # healthy refs/snapshot, no .incomplete, no broken links
    PARTIAL = "partial"       # *.incomplete blobs / stale locks present
    ABORTED = "aborted"       # broken symlinks, empty snapshot, truncated weights
    UNKNOWN = "unknown"       # not classified (yet)


class LinkStatus(str, Enum):
    """Outcome of tracing a path through the symlink graph."""

    REAL = "real"             # 0 hops — plain file / directory
    SYMLINK = "symlink"       # 1 hop — standard HF snapshot -> blob link
    CASCADED = "cascaded"     # 2+ hops — e.g. snapshot -> model blob -> hub blob
    BROKEN = "broken"         # final target does not exist
    LOOP = "loop"             # symlink cycle detected (never hangs)
    DENIED = "denied"         # PermissionError / OSError while tracing


class StorageTier(str, Enum):
    """Where a path physically lives."""

    HOT = "hot"
    COLD = "cold"
    OTHER = "other"
    UNKNOWN = "unknown"


class MoveStyle(str, Enum):
    """How the move engine relocates a model directory."""

    SYMLINK = "symlink"  # Move & Symlink: destination + single dir symlink back
    PRUNE = "prune"      # Prune & Move: copy resolved files, detach from HF cache


class RootKind(str, Enum):
    """Which kind of cache tree / model storage a root represents (SP-11)."""

    HF_CACHE = "hf_cache"                    # primary Hugging Face hub cache
    HF_CACHE_EXTERNAL = "hf_cache_external"  # user-added extra HF-style cache
    UNSLOTH = "unsloth"                      # Unsloth Studio / Desktop storage
    LMSTUDIO = "lmstudio"                    # LM Studio models folder
    MODELS_FOLDER = "models_folder"          # arbitrary model-storage folder


class LayoutKind(str, Enum):
    """On-disk arrangement of a root or model directory (SP-11/SP-12)."""

    HF_HUB = "hf_hub"                    # models--* dirs / blobs/ (classic or shared)
    PUBLISHER_MODEL = "publisher_model"  # <publisher>/<model>/files…
    FLAT = "flat"                        # <model>/files…
    UNKNOWN = "unknown"                  # not classified (yet)


def _enum_or(enum_cls, value, default):
    """Best-effort enum coercion: unknown values fall back to ``default``."""
    if isinstance(value, enum_cls):
        return value
    try:
        return enum_cls(value)
    except (ValueError, TypeError):
        return default


# --------------------------------------------------------------------------- #
# Frozen value objects
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class MountInfo:
    """One entry of /proc/mounts (SP-02 fills these)."""

    device: str = ""
    mountpoint: Path | None = None
    fstype: str = ""
    options: tuple[str, ...] = ()
    read_only: bool = False
    is_bind: bool = False  # ADL-14 (SP-02): duplicate device string or none/bind fstype

    @property
    def label(self) -> str:
        """Display label for the UI 'Storage & Symlinks' column (ADL-14)."""
        return f"{self.fstype} on {self.device}"

    def to_dict(self) -> dict:
        return {
            "device": self.device,
            "mountpoint": str(self.mountpoint) if self.mountpoint is not None else None,
            "fstype": self.fstype,
            "options": list(self.options),
            "read_only": self.read_only,
            "is_bind": self.is_bind,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "MountInfo":
        mp = data.get("mountpoint")
        return cls(
            device=str(data.get("device", "")),
            mountpoint=Path(mp) if mp is not None else None,
            fstype=str(data.get("fstype", "")),
            options=tuple(str(o) for o in data.get("options", ()) or ()),
            read_only=bool(data.get("read_only", False)),
            is_bind=bool(data.get("is_bind", False)),
        )


@dataclass
class ModelRoot:
    """One cache tree / model storage root (SP-11).

    Mutable (discovery and scans fill the facts progressively) with a JSON
    round-trip via :meth:`to_dict` / :meth:`from_dict`.  New fields must always
    be appended with defaults so old JSON keeps loading.
    """

    id: str = ""
    kind: RootKind = RootKind.HF_CACHE
    path: Path | None = None
    label: str = ""
    source: str = ""                # detection rule, e.g. "env:HF_HUB_CACHE", "user"
    enabled: bool = True
    user_defined: bool = False
    exists: bool = False
    real_path: Path | None = None
    layout: LayoutKind = LayoutKind.UNKNOWN
    read_only: bool = False
    mount: MountInfo | None = None
    model_count: int = 0
    total_unique_bytes: int = 0
    total_logical_bytes: int = 0
    warnings: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    _DEFAULT_LABELS = {
        RootKind.HF_CACHE: "Hugging Face cache",
        RootKind.HF_CACHE_EXTERNAL: "External HF cache",
        RootKind.UNSLOTH: "Unsloth Studio models",
        RootKind.LMSTUDIO: "LM Studio models",
        RootKind.MODELS_FOLDER: "Models folder",
    }

    @property
    def display_name(self) -> str:
        """User-facing label: explicit ``label`` or the per-kind default."""
        if self.label:
            return self.label
        kind = self.kind if isinstance(self.kind, RootKind) else _enum_or(RootKind, self.kind, RootKind.HF_CACHE)
        return self._DEFAULT_LABELS.get(kind, "Models folder")

    @property
    def is_hf_layout(self) -> bool:
        """True when this root uses the HF hub layout (``models--*`` + blobs)."""
        layout = self.layout if isinstance(self.layout, LayoutKind) else _enum_or(LayoutKind, self.layout, LayoutKind.UNKNOWN)
        return layout is LayoutKind.HF_HUB

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind.value if isinstance(self.kind, Enum) else str(self.kind),
            "path": str(self.path) if self.path is not None else None,
            "label": self.label,
            "source": self.source,
            "enabled": self.enabled,
            "user_defined": self.user_defined,
            "exists": self.exists,
            "real_path": str(self.real_path) if self.real_path is not None else None,
            "layout": self.layout.value if isinstance(self.layout, Enum) else str(self.layout),
            "read_only": self.read_only,
            "mount": self.mount.to_dict() if self.mount is not None else None,
            "model_count": self.model_count,
            "total_unique_bytes": self.total_unique_bytes,
            "total_logical_bytes": self.total_logical_bytes,
            "warnings": list(self.warnings),
            "problems": list(self.problems),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ModelRoot":
        """Tolerant build: unknown keys ignored, missing keys defaulted."""
        if not isinstance(data, dict):
            data = {}
        warns: list[str] = []
        kind_raw = data.get("kind", RootKind.HF_CACHE.value)
        kind = _enum_or(RootKind, kind_raw, RootKind.HF_CACHE)
        if not isinstance(kind_raw, (RootKind, str)) or (isinstance(kind_raw, str) and kind.value != kind_raw):
            warns.append(f"unknown root kind {kind_raw!r}")
        layout_raw = data.get("layout", LayoutKind.UNKNOWN.value)
        layout = _enum_or(LayoutKind, layout_raw, LayoutKind.UNKNOWN)
        if not isinstance(layout_raw, (LayoutKind, str)) or (isinstance(layout_raw, str) and layout.value != layout_raw):
            warns.append(f"unknown root layout {layout_raw!r}")
        path = data.get("path")
        real_path = data.get("real_path")
        mount = data.get("mount")
        warnings = [str(w) for w in data.get("warnings", ()) or ()] + warns
        problems = [str(p) for p in data.get("problems", ()) or ()]
        return cls(
            id=str(data.get("id", "") or ""),
            kind=kind,
            path=Path(path) if path is not None else None,
            label=str(data.get("label", "") or ""),
            source=str(data.get("source", "") or ""),
            enabled=bool(data.get("enabled", True)),
            user_defined=bool(data.get("user_defined", False)),
            exists=bool(data.get("exists", False)),
            real_path=Path(real_path) if real_path is not None else None,
            layout=layout,
            read_only=bool(data.get("read_only", False)),
            mount=MountInfo.from_dict(mount) if isinstance(mount, dict) else None,
            model_count=int(data.get("model_count", 0) or 0),
            total_unique_bytes=int(data.get("total_unique_bytes", 0) or 0),
            total_logical_bytes=int(data.get("total_logical_bytes", 0) or 0),
            warnings=warnings,
            problems=problems,
        )


@dataclass(frozen=True)
class SymlinkHop:
    """A single step of a symlink chain."""

    path: Path
    raw_target: str = ""          # exactly what os.readlink() returned
    resolved: Path | None = None  # path after following this hop (may not exist)
    exists: bool = False


@dataclass(frozen=True)
class BlobRef:
    """One blob in the hub-level shared-blob store or a model-local blob."""

    path: Path
    size: int = 0
    referrers: tuple[str, ...] = ()          # e.g. "models--org--name/blobs/<sha>"
    refcount: int = 0                        # normally len(referrers); explicit for speed
    shared: bool = False                     # referenced by more than one model
    is_incomplete: bool = False              # a *.incomplete download still in flight
    is_hub_blob: bool = False                # lives under hub/blobs/<xx>/ (shared store)
    # ADL-45 (SP-11): owning root id — appended last so old constructors/JSON work.
    root_id: str = ""

    def to_dict(self) -> dict:
        return {
            "path": str(self.path),
            "size": self.size,
            "referrers": list(self.referrers),
            "refcount": self.refcount,
            "shared": self.shared,
            "is_incomplete": self.is_incomplete,
            "is_hub_blob": self.is_hub_blob,
            "root_id": self.root_id,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "BlobRef":
        return cls(
            path=Path(data["path"]),
            size=int(data.get("size", 0)),
            referrers=tuple(str(r) for r in data.get("referrers", ()) or ()),
            refcount=int(data.get("refcount", 0)),
            shared=bool(data.get("shared", False)),
            is_incomplete=bool(data.get("is_incomplete", False)),
            is_hub_blob=bool(data.get("is_hub_blob", False)),
            root_id=str(data.get("root_id", "") or ""),
        )


@dataclass(frozen=True)
class FileEntry:
    """One snapshot file with its traced symlink chain."""

    rel_path: str                  # path relative to the snapshot dir, e.g. "Q4_K_M.gguf"
    snapshot_path: Path | None = None
    chain: SymlinkChain | None = None
    size: int = 0                  # logical size of the final target (0 if unknown/broken)
    quant: str | None = None       # detected quantization label, e.g. "Q4_K_M"
    is_weight: bool = False

    def to_dict(self) -> dict:
        return {
            "rel_path": self.rel_path,
            "snapshot_path": str(self.snapshot_path) if self.snapshot_path is not None else None,
            "chain": self.chain.to_dict() if self.chain is not None else None,
            "size": self.size,
            "quant": self.quant,
            "is_weight": self.is_weight,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "FileEntry":
        sp = data.get("snapshot_path")
        ch = data.get("chain")
        return cls(
            rel_path=str(data["rel_path"]),
            snapshot_path=Path(sp) if sp is not None else None,
            chain=SymlinkChain.from_dict(ch) if ch is not None else None,
            size=int(data.get("size", 0)),
            quant=data.get("quant"),
            is_weight=bool(data.get("is_weight", False)),
        )


# --------------------------------------------------------------------------- #
# Mutable records
# --------------------------------------------------------------------------- #
class SymlinkChain:
    """The full path a snapshot entry traverses through the symlink graph."""

    __slots__ = (
        "start",
        "hops",
        "final_target",
        "final_exists",
        "status",
        "cross_device",
        "error",
    )

    def __init__(
        self,
        start: Path | None = None,
        hops: list[SymlinkHop] | None = None,
        final_target: Path | None = None,
        final_exists: bool = False,
        status: LinkStatus = LinkStatus.REAL,
        cross_device: bool = False,
        error: str | None = None,
    ) -> None:
        self.start = start
        self.hops: list[SymlinkHop] = hops if hops is not None else []
        self.final_target = final_target
        self.final_exists = final_exists
        self.status = status
        self.cross_device = cross_device
        self.error = error

    # -- derived views ----------------------------------------------------- #
    @property
    def hop_count(self) -> int:
        """Number of symlinks traversed (0 = plain real file)."""
        return len(self.hops)

    @property
    def label(self) -> str:
        """Human-readable status for the UI 'Storage & Symlinks' column."""
        n = self.hop_count
        if self.status is LinkStatus.REAL:
            return "Real file"
        if self.status is LinkStatus.SYMLINK:
            return "1-hop"
        if self.status is LinkStatus.CASCADED:
            return f"Cascaded ({n}-hop)"
        if self.status is LinkStatus.BROKEN:
            return "Broken"
        if self.status is LinkStatus.LOOP:
            return "Loop"
        if self.status is LinkStatus.DENIED:
            return "Denied"
        return f"Cascaded ({n}-hop)"

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return (
            f"SymlinkChain(start={str(self.start)!r}, hops={self.hop_count}, "
            f"status={self.status.value!r}, final_exists={self.final_exists})"
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SymlinkChain):
            return NotImplemented
        return (
            self.start == other.start
            and self.hops == other.hops
            and self.final_target == other.final_target
            and self.final_exists == other.final_exists
            and self.status is other.status
            and self.cross_device == other.cross_device
            and self.error == other.error
        )

    def to_dict(self) -> dict:
        return {
            "start": str(self.start) if self.start is not None else None,
            "hops": [
                {
                    "path": str(h.path),
                    "raw_target": h.raw_target,
                    "resolved": str(h.resolved) if h.resolved is not None else None,
                    "exists": h.exists,
                }
                for h in self.hops
            ],
            "final_target": str(self.final_target) if self.final_target is not None else None,
            "final_exists": self.final_exists,
            "status": self.status.value,
            "cross_device": self.cross_device,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SymlinkChain":
        hops = [
            SymlinkHop(
                path=Path(h["path"]),
                raw_target=str(h.get("raw_target", "")),
                resolved=Path(h["resolved"]) if h.get("resolved") is not None else None,
                exists=bool(h.get("exists", False)),
            )
            for h in data.get("hops", ()) or ()
        ]
        ft = data.get("final_target")
        start = data.get("start")
        return cls(
            start=Path(start) if start is not None else None,
            hops=hops,
            final_target=Path(ft) if ft is not None else None,
            final_exists=bool(data.get("final_exists", False)),
            status=LinkStatus(data.get("status", LinkStatus.REAL.value)),
            cross_device=bool(data.get("cross_device", False)),
            error=data.get("error"),
        )


@dataclass
class ModelEntry:
    """One ``models--<org>--<name>`` directory, filled progressively by the scanner."""

    repo_id: str = ""              # "<org>/<name>"
    org: str = ""
    name: str = ""
    path: Path | None = None       # cache location as seen (may itself be a symlink)
    real_path: Path | None = None  # resolved real location (target of that symlink)
    state: CacheState = CacheState.UNKNOWN
    size_logical: int = 0          # bytes reachable via snapshots, each blob once
    size_shared: int = 0           # part of size_logical whose blob has other referrers
    quantizations: list[str] = field(default_factory=list)
    primary_quant: str | None = None
    snapshots: list[str] = field(default_factory=list)      # commit hashes present
    refs: dict[str, str] = field(default_factory=dict)      # ref name -> commit hash
    files: list[FileEntry] = field(default_factory=list)
    chains: dict[str, SymlinkChain] = field(default_factory=dict)  # rel_path -> chain
    storage_tier: StorageTier = StorageTier.UNKNOWN
    mount: MountInfo | None = None
    external_symlink: bool = False   # model dir is a symlink pointing outside the cache
    read_only: bool = False           # mount/dir is read-only -> no destructive actions
    shared_blobs: list[str] = field(default_factory=list)  # blob ids shared with other models
    incomplete_files: list[str] = field(default_factory=list)
    lock_files: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    # ADL-18 (SP-04): locks whose mtime is older than 24 h — informational only,
    # never influences ``state``.  Appended last so positional construction of
    # the earlier fields keeps working.
    stale_locks: list[str] = field(default_factory=list)
    # ADL-45 (SP-11): multi-root identity — appended with HF defaults so old
    # scans/JSON and positional construction keep working.
    root_id: str = ""
    root_kind: RootKind = RootKind.HF_CACHE
    layout: LayoutKind = LayoutKind.HF_HUB

    def __post_init__(self) -> None:
        # Keep repo_id / org / name consistent however they were provided.
        if self.org and self.name and not self.repo_id:
            self.repo_id = f"{self.org}/{self.name}"
        elif self.repo_id and not (self.org or self.name):
            org, sep, name = self.repo_id.partition("/")
            if sep:
                self.org, self.name = org, name

    # -- derived views ----------------------------------------------------- #
    @property
    def size_exclusive(self) -> int:
        """Bytes that are safe to free without affecting other models."""
        return self.size_logical - self.size_shared

    @property
    def dirname(self) -> str:
        """The on-disk cache directory name, e.g. ``models--unsloth--Qwen4-35B-A3B-GGUF``."""
        return f"models--{self.org}--{self.name}"

    # -- parsing ------------------------------------------------------------ #
    @staticmethod
    def from_dirname(dirname: str) -> tuple[str, str]:
        """Split ``models--<org>--<name>`` on the FIRST ``--`` only.

        Names may contain ``--`` themselves (e.g. ``unsloth/Llama-3--8B``), so
        only the leading separator is structural.  Raises ``ValueError`` when
        the string is not a model directory name.
        """
        prefix = "models--"
        rest = dirname[len(prefix):] if dirname.startswith(prefix) else dirname
        org, sep, name = rest.partition("--")
        if not sep or not org or not name:
            raise ValueError(f"not an HF model dirname: {dirname!r}")
        return org, name

    def to_dict(self) -> dict:
        d = {}
        for f in _dataclass_fields(self):
            v = getattr(self, f.name)
            if isinstance(v, Enum):
                v = v.value
            elif isinstance(v, Path):
                v = str(v)
            elif isinstance(v, MountInfo):
                v = v.to_dict()
            elif isinstance(v, list):
                v = [
                    (x.to_dict() if isinstance(x, FileEntry) else x) for x in v
                ]
            elif isinstance(v, dict):
                v = {k: (c.to_dict() if isinstance(c, SymlinkChain) else c) for k, c in v.items()}
            d[f.name] = v
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "ModelEntry":
        kwargs: dict = {}
        names = {f.name for f in _dataclass_fields(cls)}
        for k, v in data.items():
            if k not in names:
                continue
            if k == "state":
                v = CacheState(v)
            elif k == "storage_tier":
                v = StorageTier(v)
            elif k == "root_kind":
                v = _enum_or(RootKind, v, RootKind.HF_CACHE)
            elif k == "layout":
                v = _enum_or(LayoutKind, v, LayoutKind.HF_HUB)
            elif k in ("path", "real_path") and v is not None:
                v = Path(v)
            elif k == "mount" and v is not None:
                v = MountInfo.from_dict(v)
            elif k == "files":
                v = [FileEntry(rel_path=f["rel_path"], snapshot_path=Path(f["snapshot_path"]) if f.get("snapshot_path") else None, chain=(SymlinkChain.from_dict(f["chain"]) if f.get("chain") else None), size=int(f.get("size", 0)), quant=f.get("quant"), is_weight=bool(f.get("is_weight", False))) for f in v or ()]
            elif k == "chains":
                v = {rk: SymlinkChain.from_dict(cv) for rk, cv in (v or {}).items()}
            kwargs[k] = v
        return cls(**kwargs)


@dataclass
class CacheScan:
    """Result of one full scan of a HF cache root."""

    cache_root: Path | None = None      # as discovered (may be a symlink)
    real_root: Path | None = None       # fully resolved
    mount: MountInfo | None = None
    models: list[ModelEntry] = field(default_factory=list)
    hub_blobs: list[BlobRef] = field(default_factory=list)
    total_unique_bytes: int = 0         # each distinct blob counted once, whole cache
    total_logical_bytes: int = 0        # sum of per-model size_logical (shared blobs twice)
    scanned_at: datetime | None = None
    duration_s: float | None = None
    warnings: list[str] = field(default_factory=list)
    read_only: bool = False
    source: str = ""                    # e.g. "env:HF_HUB_CACHE", "config", "default"
    # ADL-45 (SP-11): every discovered tree in the scan, appended last; old
    # scans without roots load with ``[]``.
    roots: list[ModelRoot] = field(default_factory=list)

    # -- JSON round-trip ------------------------------------------------------ #
    def to_dict(self) -> dict:
        d = {
            "cache_root": str(self.cache_root) if self.cache_root is not None else None,
            "real_root": str(self.real_root) if self.real_root is not None else None,
            "mount": self.mount.to_dict() if self.mount is not None else None,
            "models": [m.to_dict() for m in self.models],
            "hub_blobs": [b.to_dict() for b in self.hub_blobs],
            "total_unique_bytes": self.total_unique_bytes,
            "total_logical_bytes": self.total_logical_bytes,
            "scanned_at": self.scanned_at.isoformat() if self.scanned_at is not None else None,
            "duration_s": self.duration_s,
            "warnings": list(self.warnings),
            "read_only": self.read_only,
            "source": self.source,
            "roots": [r.to_dict() for r in self.roots],
        }
        return d

    def to_json(self, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)

    @classmethod
    def from_dict(cls, data: dict) -> "CacheScan":
        sa = data.get("scanned_at")
        dur = data.get("duration_s")
        return cls(
            cache_root=Path(data["cache_root"]) if data.get("cache_root") is not None else None,
            real_root=Path(data["real_root"]) if data.get("real_root") is not None else None,
            mount=MountInfo.from_dict(data["mount"]) if data.get("mount") is not None else None,
            models=[ModelEntry.from_dict(m) for m in data.get("models", ()) or ()],
            hub_blobs=[BlobRef.from_dict(b) for b in data.get("hub_blobs", ()) or ()],
            total_unique_bytes=int(data.get("total_unique_bytes", 0)),
            total_logical_bytes=int(data.get("total_logical_bytes", 0)),
            scanned_at=datetime.fromisoformat(sa) if sa else None,
            duration_s=float(dur) if dur is not None else None,
            warnings=[str(w) for w in data.get("warnings", ()) or ()],
            read_only=bool(data.get("read_only", False)),
            source=str(data.get("source", "")),
            roots=[ModelRoot.from_dict(r) for r in data.get("roots", ()) or () if isinstance(r, dict)],
        )

    @classmethod
    def from_json(cls, text: str) -> "CacheScan":
        return cls.from_dict(json.loads(text))


# --------------------------------------------------------------------------- #
# multi-root helpers (SP-11 req. 5) — re-exported by ``roots.py``
# --------------------------------------------------------------------------- #
def root_for_model(scan: CacheScan, model: ModelEntry) -> ModelRoot | None:
    """The :class:`ModelRoot` owning ``model`` (``None`` for legacy scans).

    Primary lookup is ``model.root_id``; when that is empty or unknown the
    root whose real path contains ``model.real_path`` (longest prefix wins)
    is returned.  Scans without ``roots`` yield ``None``.
    """
    roots = list(getattr(scan, "roots", None) or ())
    if not roots:
        return None
    if model.root_id:
        for r in roots:
            if r.id == model.root_id:
                return r
    target = model.real_path if model.real_path is not None else model.path
    if target is None:
        return None
    try:
        target_abs = Path(os.path.abspath(str(target)))
    except (OSError, ValueError, RuntimeError):
        return None
    best: ModelRoot | None = None
    best_depth = -1
    for r in roots:
        base = r.real_path if r.real_path is not None else r.path
        if base is None:
            continue
        try:
            base_abs = Path(os.path.abspath(str(base)))
            if target_abs == base_abs or target_abs.is_relative_to(base_abs):
                depth = len(base_abs.parts)
                if depth > best_depth:
                    best, best_depth = r, depth
        except (OSError, ValueError, RuntimeError):
            continue
    return best


def models_in_root(scan: CacheScan, root_id: str) -> list[ModelEntry]:
    """Models tagged with ``root_id`` (exact match; ``""`` = legacy/untagged)."""
    rid = root_id or ""
    return [m for m in scan.models if (m.root_id or "") == rid]


def group_models_by_root(scan: CacheScan) -> dict[str, list[ModelEntry]]:
    """Group ``scan.models`` by ``root_id`` in ``scan.roots`` order.

    Unknown / untagged models come last under the ``""`` key (so a legacy scan
    without roots still yields one group).  Every discovered root gets a key,
    even when it has no models.
    """
    roots = list(getattr(scan, "roots", None) or ())
    groups: dict[str, list[ModelEntry]] = {}
    for r in roots:
        groups.setdefault(r.id, [])
    rest: list[ModelEntry] = []
    for m in scan.models:
        rid = m.root_id or ""
        if rid and rid in groups:
            groups[rid].append(m)
        else:
            rest.append(m)
    if rest:
        groups[""] = groups.get("", []) + rest
    return groups
